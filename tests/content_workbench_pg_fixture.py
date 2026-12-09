"""Cross-language disposable PostgreSQL fixture; never accepts a remote target.

Node service tests can seed -> save/revise/submit -> review -> readback using
the real SQL schema and real Python audit adapter with an in-memory transport.
These model responses are invented fixtures, not live model acceptance.
"""

import json
import os
from pathlib import Path
import sys
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xautoposter.ai import OpenAI  # noqa: E402
from xautoposter.config import load  # noqa: E402
from xautoposter.content_workbench import export_existing_briefs, review_one_locked  # noqa: E402
from xautoposter.database import Database  # noqa: E402
from xautoposter.demo import FixtureAI, FixtureBuffer, news_fixtures  # noqa: E402
from xautoposter.pipeline import Pipeline  # noqa: E402
from xautoposter.quality import eligible_clusters  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 23, 8, 0, tzinfo=UTC)


def local_url():
    value = os.environ.get('TEST_DATABASE_URL', '')
    parsed = urlsplit(value)
    if (parsed.scheme not in ('postgres', 'postgresql') or parsed.hostname not in ('127.0.0.1', 'localhost')
            or parsed.path != '/studio_test' or parsed.port != 55439
            or parsed.username != 'test' or parsed.password or parsed.query):
        raise ValueError('disposable_loopback_studio_test_required')
    return value


class OfflineAudit:
    def __init__(self):
        self.calls = 0

    def json(self, url, *, payload, headers):
        if url != 'https://api.openai.com/v1/responses' or payload['text']['format']['name'] != 'audit':
            raise AssertionError('Only an offline independent-audit fixture is supported')
        data = json.loads(payload['input'][0]['content'])
        # Actual request schema is read rather than constructing fake database receipts.
        drafts = data['posts']
        self.calls += 1
        reviews = FixtureAI().audit(drafts, [], NOW)
        return {'status': 'completed', 'usage': {'input_tokens': 1000, 'output_tokens': 100,
            'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0}},
            'output': [{'type': 'message', 'content': [{'type': 'output_text',
                        'text': json.dumps({'reviews': reviews})}]}]}, {}


def fixture_pipeline(db):
    cfg = load(ROOT / 'config/settings.json')
    cfg['sources'] = []
    cfg['ai'].update(budget_limits_enabled=True, daily_budget_usd=10, monthly_budget_usd=100)
    transport = OfflineAudit()
    return Pipeline(cfg, db, None, OpenAI('unissued-offline-fixture', transport, db, cfg),
                    FixtureBuffer(), None), transport


def main(mode):
    if mode == 'reset':
        # Only the hard-coded disposable loopback database accepted by local_url.
        import psycopg
        with psycopg.connect(local_url(), autocommit=True) as connection:
            connection.execute('DROP SCHEMA IF EXISTS xstudio CASCADE')
            connection.execute('DROP SCHEMA IF EXISTS xautoposter CASCADE')
        return {'fixture': True, 'reset': True}
    db = Database(local_url(), initialize=mode in ('seed', 'chat-seed'))
    try:
        if mode in ('seed', 'chat-seed'):
            found = db.one("SELECT to_regclass('xstudio.studio_briefs') AS name")['name']
            if not found:
                db.conn.execute((ROOT / 'supabase/migrations/20261023051738_chat_content_workbench_private.sql').read_text(),
                                prepare=False)
            db.set_paused(False, 'synthetic cross-language fixture only', NOW)
            pipeline, _ = fixture_pipeline(db)
            news = news_fixtures(NOW, batch=int(uuid.uuid4().hex[:6], 16), count=1)
            db.add_news(news, NOW)
            if mode == 'chat-seed':
                from xautoposter.chat_selection import prepare_chat_sources
                pipeline.cfg['sources'] = [{'id': 'fixture', 'kind': 'rss', 'url': 'https://fixture.example/feed',
                    'allowed_domains': ['fixture.example'], 'publisher': news[0]['publisher'], 'trust': .95,
                    'primary': True, 'enabled': False}]
                with db.lock() as acquired:
                    if not acquired:
                        raise AssertionError('fixture worker lock unavailable')
                    supply = prepare_chat_sources(pipeline, NOW)
                brief = db.one('SELECT * FROM xstudio.studio_briefs')
                return {'fixture': True, 'brief_id': brief['id'], 'text': '先看清资料的适用边界，再决定采用。',
                    'claims': [{'statement': '开放了校准记录', 'source_id': news[0]['id'], 'quote': news[0]['summary']}],
                    'selection': {'title': '公开资料的适用边界', 'content_type': 'ai_news',
                        'news_ids': [news[0]['id']], 'reason': '补充具体使用条件。'},
                    'clock_ms': int(NOW.timestamp() * 1000), 'supply': supply}
            cluster = eligible_clusters(FixtureAI().rank(news, [], NOW), news, pipeline.cfg, [])[0]
            job_id = str(uuid.uuid4())
            db.save_content_job(job_id, pipeline.content_config_hash(), 'complete',
                {'clusters': [cluster], 'writing_context': {}, 'content_strategy': {}},
                NOW + timedelta(hours=2), NOW)
            with db.lock() as acquired:
                if not acquired:
                    raise AssertionError('fixture worker lock unavailable')
                report = export_existing_briefs(pipeline, NOW)
            brief = db.one('SELECT * FROM xstudio.studio_briefs WHERE source_job_id=?', (job_id,))
            raw = FixtureAI().compose([cluster], NOW)[0]
            return {'fixture': True, 'brief_id': brief['id'], 'text': raw['body'], 'claims': raw['claims'],
                    'clock_ms': int(NOW.timestamp() * 1000), 'source_digest': brief['source_digest'], 'supply': report}
        if mode == 'review':
            pipeline, transport = fixture_pipeline(db)
            with db.lock() as acquired:
                if not acquired:
                    raise AssertionError('fixture worker lock unavailable')
                report = review_one_locked(pipeline, NOW, 'offline-cross-language',
                                          publication_slots=[NOW + timedelta(hours=1)])
            return {'fixture': True, 'report': report, 'fixture_http_calls': transport.calls,
                    'publications': pipeline.publisher.create_calls, 'real_model_calls': 0}
        if mode == 'readback':
            return {'fixture': True,
                'drafts': db.rows('SELECT id,current_revision,status,approval_post_id,audit_usage_id FROM xstudio.studio_drafts'),
                'ready': db.rows("SELECT id,status,text,evidence_json FROM posts WHERE status='ready'"),
                'usage': db.rows('SELECT id,stage,result,effective_usd FROM api_usage'),
                'pause': db.paused()['paused']}
        raise ValueError('mode_must_be_seed_review_or_readback')
    finally:
        db.close()


if __name__ == '__main__':
    print(json.dumps(main(sys.argv[1]), ensure_ascii=False))
