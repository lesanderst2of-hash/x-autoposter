#!/bin/bash
set -euo pipefail
cd /opt/xautoposter
python3 -m venv .venv
.venv/bin/pip install --disable-pip-version-check -q -r requirements.txt -r requirements-x-reader.txt
.venv/bin/python - <<'PY'
import json,pathlib
from xautoposter.config import load, validate
from xautoposter.production_config import build_production_config
p=pathlib.Path('/var/lib/xautoposter/config')
profile=json.loads(pathlib.Path('config/production-profile.json').read_text())
c=build_production_config(load('config/settings.json'),profile)
c['schedule']['interval_hours']=1
c['schedule']['cron_utc']='17 * * * *'
c['x_tracking']['agent_reach']['interval_minutes']=60
c['x_tracking']['agent_reach']['search_min_likes']=5
c['x_tracking']['max_results']=20
c['buffer']['batch_snapshot_reads']=True
for source in c['sources']:
    if source['id']=='ledger-official':
        source['enabled']=True
# Keep the existing provider quota protections until real rate limits are verified.
validate(c)
(p/'settings.json').write_text(json.dumps(c,ensure_ascii=False,indent=2)+'\n')
(p/'production-profile.json').write_text(json.dumps(profile)+'\n')
PY
chown -R xautoposter:xautoposter /var/lib/xautoposter
chmod 700 /var/lib/xautoposter
chmod 600 /var/lib/xautoposter/config/*.json
install -m 0644 deploy/x-autoposter.service /etc/systemd/system/x-autoposter.service
install -m 0644 deploy/x-autoposter.timer /etc/systemd/system/x-autoposter.timer
systemctl daemon-reload
systemd-analyze verify /etc/systemd/system/x-autoposter.service /etc/systemd/system/x-autoposter.timer
echo 'RUNTIME_INSTALLED_TIMER_NOT_ENABLED'
