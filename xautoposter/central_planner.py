"""Small durable planner; browser polling never creates provider requests."""
import json
import uuid

from .central_config import validate_config
from .util import now_utc


def key(value):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'central-plan:' + value))


def plan(control, *, clock=now_utc):
    now = clock()
    state = control.config_state()
    if state['status'] != 'applied' or not state['applied']:
        return {'state': 'configuration_pending', 'enqueued': 0}
    cfg, version = validate_config(state['applied']), state['applied_version']
    switches = control.switches(now)
    paused = {s['module'] for s in switches if s['desired_paused']}
    db = control.db
    active = db.rows(f'SELECT kind,payload_json FROM {control.table("tasks")} '
                     "WHERE status IN ('queued','running','uncertain') ORDER BY created_at LIMIT 500")
    if len(active) >= 500:
        return {'state': 'queue_capacity', 'enqueued': 0}
    count = 0
    def enqueue(kind, payload, identity):
        nonlocal count
        oid = key(str(version) + ':' + identity)
        if db.one(f'SELECT id FROM {control.table("operations")} WHERE id=?', (oid,)):
            return None
        receipt = control.enqueue_task(kind=kind, payload=payload, config_version=version,
            operation_id=oid, actor='system:planner', now=now, max_attempts=1)
        count += 1
        return receipt
    # Normal publication already performs official reconciliation. While it is
    # stopped, one independent hourly read keeps receipts moving without adding
    # 1,440 channel queries/day to the original 90-call daily Buffer budget.
    core = 'xautoposter.' if db.pg else ''
    publication = control.state(now)['publication']
    publish_allowed = (not publication['desired_paused'] and 'publisher' not in paused
                       and 'global' not in paused and cfg['automation']['mode'] != 'manual')
    studio_only = cfg['automation']['publication_scope'] == 'studio_only'
    if ((cfg['postbox']['enabled'] or studio_only) and (not publish_allowed or studio_only)
            and not any(t['kind'] == 'reconcile' for t in active)
            and db.one(f'SELECT id FROM {core}posts '
                       "WHERE status IN ('queued','sending','uncertain') LIMIT 1")):
        enqueue('reconcile', {}, 'reconcile:' + str(int(now.timestamp()) // 3600))
    if cfg['automation']['mode'] == 'manual':
        return {'state': 'manual', 'enqueued': count}
    if next(s['desired_paused'] for s in switches if s['module'] == 'global'):
        return {'state': 'paused', 'enqueued': count}
    if cfg['postbox']['enabled'] and 'postbox' not in paused:
        if not any(t['kind'] == 'sync_postbox' for t in active):
            window = int(now.timestamp()) // cfg['postbox']['interval_seconds']
            enqueue('sync_postbox', {}, f'postbox:{window}')
    if not cfg['postbox']['enabled'] and cfg['tikhub']['enabled']:
        window = int(now.timestamp()) // cfg['tikhub']['interval_seconds']
        for platform, settings in cfg['tikhub']['platforms'].items():
            if not settings['enabled'] or 'tikhub_' + platform in paused:
                continue
            if any(t['kind'] == 'collect_tikhub' and json.loads(t['payload_json']).get('platform') == platform for t in active):
                continue
            enqueue('collect_tikhub', {'platform': platform}, f'collect:{platform}:{window}')
    prefix = 'xcontrol.' if db.pg else ''
    core = 'xautoposter.' if db.pg else ''
    studio = 'xstudio.' if db.pg else ''
    newest = (None if cfg['postbox']['enabled'] else
              db.one(f'SELECT MAX(observed_at) AS latest FROM {prefix}central_sources')['latest'])
    if newest and 'topics' not in paused and not any(t['kind'] == 'build_topics' for t in active):
        enqueue('build_topics', {}, 'topics:' + newest)
    if cfg['gemini']['enabled'] and 'gemini_text' not in paused:
        ready = db.one(f"SELECT COUNT(*) AS n FROM {core}posts WHERE status='ready'")['n']
        drafts = db.one(f'SELECT COUNT(*) AS n FROM {studio}studio_drafts d JOIN {prefix}central_draft_meta m '
            "ON m.draft_id=d.id WHERE d.status IN ('editing','queued','auditing') AND m.frozen=0")['n']
        generating = sum(t['kind'] == 'generate_text' for t in active)
        inventory = ready + drafts + generating
        if inventory < cfg['automation']['inventory_low']:
            capacity = max(0, cfg['automation']['inventory_high'] - inventory)
            topics = db.rows(f'SELECT t.id,t.revision,t.payload_json FROM {prefix}central_topics t '
                "WHERE t.status IN ('active','pinned') AND NOT EXISTS (SELECT 1 FROM "
                f'{prefix}central_evidence e JOIN {prefix}central_draft_meta m ON m.evidence_id=e.id '
                'WHERE e.topic_id=t.id) AND NOT EXISTS (SELECT 1 FROM '
                f'{core}posts p WHERE p.topic_id=t.id) ORDER BY t.updated_at DESC,t.id LIMIT 50')
            for topic in topics:
                if capacity <= 0:
                    break
                if json.loads(topic['payload_json']).get('writable') is not True:
                    continue
                if any(t['kind'] == 'generate_text' and json.loads(t['payload_json']).get('topic_id') == topic['id'] for t in active):
                    continue
                enqueue('generate_text', {'topic_id': topic['id']}, 'generate:' + topic['id'] + ':' + str(topic['revision']))
                capacity -= 1
        candidates = db.rows(f'SELECT d.id,d.current_revision FROM {studio}studio_drafts d JOIN '
            f'{prefix}central_draft_meta m ON m.draft_id=d.id WHERE d.status=\'editing\' AND m.frozen=0 '
            f'AND NOT EXISTS(SELECT 1 FROM {prefix}central_content_audits a WHERE a.draft_id=d.id '
            'AND a.revision=d.current_revision) ORDER BY d.updated_at,d.id LIMIT 20')
        for row in candidates:
            if any(t['kind'] == 'audit_text' and json.loads(t['payload_json']).get('draft_id') == row['id'] for t in active):
                continue
            enqueue('audit_text', {'draft_id': row['id'], 'expected_revision': row['current_revision']},
                    'audit:' + row['id'] + ':' + str(row['current_revision']))
    # Inventory publication uses the original stable hourly bucket and global
    # single-publisher lock. Owner approvals are never manufactured here.
    if publish_allowed:
        from .studio_publishing import enqueue_confirmed
        count += enqueue_confirmed(control, now, version)
    if publish_allowed and not studio_only:
        if not any(t['kind'] == 'publish_inventory' for t in active):
            enqueue('publish_inventory', {}, 'publish:' + str(int(now.timestamp()) // 3600))
    return {'state': 'planned', 'enqueued': count}
