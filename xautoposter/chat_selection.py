"""Unranked evidence packs and owner-imported chat selections, never model calls.

A source pack is a private writing input, not an approved publication candidate.
Existing source conversion, freshness and source deduplication still apply.
"""
import json
import re
import uuid
from dataclasses import asdict
from datetime import timedelta

from .collectors import Collector
from .content_categories import CONTENT_TYPES
from .content_strategy import covered_source_keys, source_keys
from .editorial import news_blocked
from .project_supply import current_evidence_reason
from .security import sensitive
from .util import digest, iso, parse_date

MODE = 'manual_chat_sources_v1'
PACK_TYPE = 'manual_selection'
PACK_CLUSTER_FIELDS = frozenset({'key', 'label', 'content_type', 'news_ids'})
SELECTION_FIELDS = frozenset({'title', 'content_type', 'news_ids', 'reason'})


def require_preparation_privileges(db, *, collecting):
    """Check the selected role before reading a public feed; never grant access."""
    if not db.pg:
        return
    from .content_workbench import WorkbenchError

    reads = ('xautoposter.news', 'xautoposter.posts', 'xautoposter.api_usage',
             'xautoposter.control', 'xautoposter.content_jobs', 'xstudio.studio_briefs')
    inserts = {
        'xautoposter.content_jobs': ('id', 'config_hash', 'status', 'payload_json',
                                    'expires_at', 'created_at', 'updated_at'),
        'xstudio.studio_briefs': ('id', 'version', 'source_job_id', 'policy_hash',
                                 'source_digest', 'title', 'content_type', 'brief_json',
                                 'created_at', 'expires_at'),
    }
    if collecting:
        inserts['xautoposter.news'] = ('id', 'source_id', 'url', 'title', 'summary',
                                      'published_at', 'trust', 'primary_source',
                                      'publisher', 'title_hash', 'fetched_at')
    columns = [(table, column) for table, names in inserts.items() for column in names]
    missing = db.one('SELECT EXISTS(SELECT FROM unnest(?::text[]) AS t(name) '
        "WHERE NOT has_table_privilege(current_user,t.name,'SELECT')) OR EXISTS("
        'SELECT FROM unnest(?::text[],?::text[]) AS c(name,column_name) '
        "WHERE NOT has_column_privilege(current_user,c.name,c.column_name,'INSERT')) AS missing",
        (list(reads), [table for table, _ in columns], [column for _, column in columns]))
    if missing['missing']:
        raise WorkbenchError('source_preparation_permissions_missing')


class SinglePublicRead:
    """One fixed public GET, no auth, redirects or automatic read retries."""
    def __init__(self, http, url):
        self.http, self.url, self.calls = http, url, 0

    def request(self, url, *, headers=None, payload=None, **unused):
        from .content_workbench import WorkbenchError
        if self.calls or url != self.url or headers or payload is not None:
            raise WorkbenchError('single_public_read_only')
        self.calls += 1
        return self.http.request(url, safe_read=True, attempts=1)

    def json(self, url, **kwargs):
        raw, headers = self.request(url, **kwargs)
        return json.loads(raw), headers


def is_chat_pack(payload):
    return (isinstance(payload, dict) and isinstance(payload.get('content_strategy'), dict)
            and payload['content_strategy'].get('mode') == MODE)


def validate_chat_pack(payload):
    """An exact score-free variant; it cannot be mistaken for an API rank."""
    from .content_workbench import WorkbenchError
    if not isinstance(payload, dict):
        raise WorkbenchError('manual_source_pack_invalid')
    cluster, news = payload.get('cluster'), payload.get('news')
    if (not is_chat_pack(payload) or payload['content_strategy'] != {
            'mode': MODE, 'eligibility': 'source_only', 'api_rank': 'not_requested'}
            or not isinstance(cluster, dict) or set(cluster) != PACK_CLUSTER_FIELDS
            or cluster.get('content_type') != PACK_TYPE
            or not isinstance(cluster.get('key'), str) or not cluster['key'].startswith('manual_sources:')
            or not isinstance(cluster.get('label'), str) or not 1 <= len(cluster['label']) <= 2000
            or not isinstance(news, list) or not 1 <= len(news) <= 5
            or any(not isinstance(n, dict) or not isinstance(n.get('id'), str) for n in news)
            or len({n['id'] for n in news}) != len(news)
            or cluster.get('news_ids') != [n['id'] for n in news]
            or sensitive(payload)):
        raise WorkbenchError('manual_source_pack_invalid')
    required = {'id', 'source_id', 'url', 'title', 'summary', 'published_at',
                'trust', 'primary_source', 'publisher', 'title_hash'}
    if any(not required <= set(n) or not isinstance(n['summary'], str) or len(n['summary']) < 40
           or not parse_date(n['published_at']) for n in news):
        raise WorkbenchError('manual_source_pack_invalid')
    return payload


def validate_selection(selection, news):
    from .content_workbench import WorkbenchError
    if (not isinstance(selection, dict) or set(selection) != SELECTION_FIELDS
            or selection.get('content_type') not in CONTENT_TYPES
            or any(not isinstance(selection.get(k), str) or not selection[k].strip()
                   or len(selection[k]) > maximum
                   or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', selection[k])
                   for k, maximum in (('title', 500), ('reason', 2000)))
            or not isinstance(selection.get('news_ids'), list) or not 1 <= len(selection['news_ids']) <= 5
            or any(not isinstance(v, str) for v in selection['news_ids'])
            or len(set(selection['news_ids'])) != len(selection['news_ids'])
            or not set(selection['news_ids']) <= {n['id'] for n in news}
            or sensitive(selection)):
        raise WorkbenchError('manual_selection_invalid')
    return selection


def prepare_chat_sources(pipeline, now, *, news_ids=None, source_id=None, read_public_once=False, http=None):
    """Owner CLI only: reuse collected sources or one explicit public source read.

    Does not run Pipeline.run, initialize schemas, change source switches, rank,
    compose, audit, mark sources used/evaluated, reserve money or create posts.
    """
    from .content_workbench import MAX_BRIEF_BYTES, Store, WorkbenchError, encoded, sha
    if (source_id is None) != (not read_public_once) or source_id is not None and news_ids:
        raise WorkbenchError('explicit_single_public_source_required')
    if news_ids is not None and (not isinstance(news_ids, list) or not 1 <= len(news_ids) <= 5
                                 or any(not isinstance(n, str) or not n for n in news_ids)
                                 or len(set(news_ids)) != len(news_ids)):
        raise WorkbenchError('invalid_source_ids')
    db, cfg = pipeline.db, pipeline.cfg
    require_preparation_privileges(db, collecting=source_id is not None)
    before = {'posts': db.one('SELECT COUNT(*) AS n FROM posts')['n'],
              'usage': db.one('SELECT COUNT(*) AS n FROM api_usage')['n'],
              'paused': db.paused()['paused']}
    fetched = []
    if source_id is not None:
        sources = [s for s in cfg['sources'] if s['id'] == source_id]
        if (len(sources) != 1 or sources[0]['kind'] not in ('rss', 'json')
                or sources[0].get('token_env') or http is None):
            raise WorkbenchError('public_source_not_available')
        src = sources[0]
        from .collectors import validate_url
        validate_url(src['url'], src['allowed_domains'])
        collector = Collector(SinglePublicRead(http, src['url']), cfg)
        raw = collector.handlers[src['kind']](src)
        for item in raw[:cfg['collection']['max_items_per_source']]:
            n, reason = collector.convert_with_reason(src, item, now)
            if n is not None:
                fetched.append(asdict(n))
            if len(fetched) == 5:
                break
        if fetched:
            news_ids = [n['id'] for n in fetched]
        else:
            return {'status': 'no_fresh_sources', 'briefs_created': 0, 'ai_calls': 0,
                    'publications': 0, 'public_source_reads': 1}
    cutoff = now - timedelta(hours=cfg['collection']['max_age_hours'])
    recent = db.recent_posts(now - timedelta(days=cfg['retention']['dedup_days']))
    # SQL news deliberately has no X context columns. Reuse the original
    # read-only snapshot handoff to restore complete, dated author evidence;
    # a bare cached X row must never become a manual writing source.
    current_x = {}
    if cfg.get('x_tracking', {}).get('enabled') and any(
            s.get('kind') == 'x_snapshot' and s.get('enabled') for s in cfg['sources']):
        from .x_trends import SOURCE_ID, load_snapshot, report_to_news

        _, contexts = report_to_news(load_snapshot(db, cfg, now), cfg, now)
        if contexts:
            current_x = {n['id']: n for n in pipeline.fresh_candidates(now, contexts, recent)
                         if n['source_id'] == SOURCE_ID}
    covered, rejected = covered_source_keys(recent), 0
    with db.transaction():
        if fetched:
            db.add_news(fetched, now)
        candidates = db.fresh_news(cutoff, 50, news_ids=news_ids)
        accepted = []
        configured = {s['id']: s for s in cfg['sources']}
        for n in candidates:
            src = configured.get(n['source_id'])
            publisher = src.get('publisher') if src else None
            if src and src.get('kind') == 'x_snapshot':
                n = current_x.get(n['id'])
                if n is None:
                    rejected += 1
                    continue
                context = n['x_context']
                publisher = 'X公开作者:' + (context['author_id'] or context['author_handle'].casefold())
                n = {**n, 'publisher': publisher}
            if (not src or n['trust'] < cfg['editorial']['min_trust']
                    or n['publisher'] != publisher
                    or n['trust'] != src['trust'] or n['primary_source'] != int(src.get('primary', False))
                    or not parse_date(n['published_at']) or parse_date(n['published_at']) > now
                    or pipeline.news_expiry(n) <= now or len(n['summary']) < 40
                    or news_blocked(n, cfg) or sensitive(n)
                    or source_keys([n]) & covered or current_evidence_reason([n], cfg, now)
                    or pipeline.agent_evidence_reason([n], now)):
                rejected += 1
                continue
            from .collectors import validate_url
            validate_url(n['url'], src['allowed_domains'], resolve=False)
            # DB bookkeeping is not source evidence and must not change its digest.
            accepted.append({k: v for k, v in n.items() if k not in ('fetched_at', 'evaluated_at', 'used')})
            if len(accepted) == 5:
                break
        if not accepted:
            return {'status': 'no_fresh_sources', 'briefs_created': 0, 'sources_rejected': rejected,
                    'ai_calls': 0, 'publications': 0, 'public_source_reads': int(source_id is not None)}
        # Equal timestamps/trust have no guaranteed SQL row order. A different
        # read order must not manufacture another source job for the same pack.
        accepted.sort(key=lambda n: n['id'])
        config_hash = pipeline.content_config_hash()
        key = digest(encoded({'policy': config_hash, 'news': accepted}))
        job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'xstudio-source-pack:' + key))
        expiry = min(pipeline.news_expiry(n) for n in accepted)
        payload = {'version': 1, 'source_job_id': job_id, 'policy_hash': config_hash,
                   'news': accepted, 'cluster': {'key': 'manual_sources:' + key,
                       'label': '待聊天选题 · ' + accepted[0]['title'],
                       'content_type': PACK_TYPE, 'news_ids': [n['id'] for n in accepted]},
                   'writing_context': {},
                   'content_strategy': {'mode': MODE, 'eligibility': 'source_only', 'api_rank': 'not_requested'},
                   'writing_instructions': '这是未经过模型评分的真实来源包。先在聊天中选题，再写私有草稿。'
                       '不要编造来源、分数、审核通过或亲测经历；没有合适话题就明确跳过。'
                       '事实只引用所选来源的逐字摘录，观点与事实分开。保存不等于审核或发布。'}
        validate_chat_pack(payload)
        raw = encoded(payload)
        if len(raw.encode()) > MAX_BRIEF_BYTES:
            raise WorkbenchError('brief_too_large')
        old = db.one('SELECT * FROM content_jobs WHERE id=?', (job_id,))
        if old is None:
            # Complete means source sealing completed, NOT editorial approval.
            # No collected/selected job is left for the automatic API worker.
            # This immutable source-only job needs INSERT, never the generic
            # content pipeline's UPSERT authority. The normal lock serializes
            # preparation; an unexpected conflicting insert rolls back the pack.
            db.execute('INSERT INTO content_jobs '
                '(id,config_hash,status,payload_json,expires_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                (job_id, config_hash, 'complete', json.dumps(
                    {'workflow': MODE, 'news': accepted, 'clusters': [], 'ranking': 'not_requested'},
                    ensure_ascii=False), iso(expiry), iso(now), iso(now)))
        elif (old['config_hash'] != config_hash or old['status'] != 'complete'
              or json.loads(old['payload_json']) != {'workflow': MODE, 'news': accepted,
                  'clusters': [], 'ranking': 'not_requested'}
              or parse_date(old['expires_at']) != expiry):
            raise WorkbenchError('manual_source_job_conflict')
        store = Store(db)
        inserted = db.execute(f'INSERT INTO {store.table("briefs")} '
            '(id,version,source_job_id,policy_hash,source_digest,title,content_type,brief_json,created_at,expires_at) '
            'VALUES(?,1,?,?,?,?,?,?,?,?) ON CONFLICT(source_job_id,source_digest) DO NOTHING',
            (str(uuid.uuid5(uuid.NAMESPACE_URL, 'xstudio-brief:' + key)), job_id, config_hash,
             sha(raw), payload['cluster']['label'], PACK_TYPE, raw, iso(now), iso(expiry))).rowcount
        after = {'posts': db.one('SELECT COUNT(*) AS n FROM posts')['n'],
                 'usage': db.one('SELECT COUNT(*) AS n FROM api_usage')['n'], 'paused': db.paused()['paused']}
        if after != before:
            raise WorkbenchError('manual_preparation_side_effect_detected')
    return {'status': 'source_pack_prepared', 'briefs_created': int(inserted == 1),
            'briefs_existing': int(inserted != 1), 'sources': len(accepted), 'sources_rejected': rejected,
            'source_job_id': job_id, 'expires_at': iso(expiry), 'eligibility': 'source_only',
            'ai_calls': 0, 'publications': 0, 'public_source_reads': int(source_id is not None)}
