"""Cross-language manual-publication fixture, exact disposable loopback only.

The caller installs reviewed SQL. This helper never migrates or resets a DB,
never creates credentials and has no model, collector or provider transport.
"""
import json
import os
from pathlib import Path
import sys
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xautoposter.chat_selection import prepare_chat_sources  # noqa: E402
from xautoposter.config import load  # noqa: E402
from xautoposter.database import Database  # noqa: E402
from xautoposter.demo import FixtureBuffer, news_fixtures  # noqa: E402
from xautoposter.manual_publication import bridge, refresh_receipts  # noqa: E402
from xautoposter.central_config import DEFAULT_CONFIG  # noqa: E402
from xautoposter.central_control import Store as Control  # noqa: E402
from xautoposter.central_workflow import Workflow  # noqa: E402
from xautoposter.studio_publishing import enqueue_confirmed, task_proof  # noqa: E402
from xautoposter.pipeline import Pipeline  # noqa: E402
from xautoposter.util import iso  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 25, 8, 0, tzinfo=UTC)
ACCOUNT = '1234567890'
CHANNEL = '0123456789abcdef01234567'
SOURCE = {'id': 'fixture', 'kind': 'rss', 'url': 'https://fixture.example/feed',
    'allowed_domains': ['fixture.example'], 'publisher': 'Synthetic fixture publisher',
    'trust': .95, 'primary': True, 'enabled': False}


def local_url():
    value = os.environ.get('TEST_MANUAL_PUBLICATION_DATABASE_URL', '')
    parsed = urlsplit(value)
    if (parsed.scheme not in ('postgres', 'postgresql') or parsed.hostname != '127.0.0.1'
            or parsed.port != 55449 or parsed.path != '/xautoposter_test_manual_chat'
            or parsed.username != 'postgres' or parsed.password or parsed.query or parsed.fragment):
        raise ValueError('exact_disposable_loopback_manual_chat_required')
    return value


class NoExternalClient:
    offline = True

    def __getattr__(self, name):
        def prohibited(*args, **kwargs):
            raise AssertionError('manual publication fixture attempted external operation')
        return prohibited


class CentralFixtureBuffer(FixtureBuffer):
    def channel_info(self, now):
        return {'id': self.channel, 'isQueuePaused': self.paused,
                'isDisconnected': False, 'isLocked': False, 'serviceId': self._x_account_id}

    def create(self, post, due, now, *, immediate=False):
        from xautoposter.central_runtime import CentralSubmissionBlocked, require_new_submission
        from xautoposter.publication import publication_for
        from xautoposter.studio_publishing import mark_transport_start
        data = {'channelId': self.channel, 'text': publication_for(post)['text'], 'assets': [],
                'needsApproval': False, 'saveToDraft': False, 'aiAssisted': True,
                'schedulingType': 'automatic', 'mode': 'shareNow' if immediate else 'customScheduled'}
        if not immediate:
            data['dueAt'] = iso(due)
        for change in ({'text': 'unconfirmed fixture'}, {'channelId': 'other-fixture-channel'},
                       {'mode': 'customScheduled' if immediate else 'shareNow'}, {'id': 'other-fixture-remote'}):
            try:
                require_new_submission(self.db, now, submission_context=self.central_submission_context,
                                       mutation_kind='publish_studio', mutation_input={**data, **change})
            except CentralSubmissionBlocked:
                self.rejected_inputs = getattr(self, 'rejected_inputs', 0) + 1
            else:
                raise AssertionError('unconfirmed provider input passed the final gate')
        require_new_submission(self.db, now, submission_context=self.central_submission_context,
                               mutation_kind='publish_studio', mutation_input=data)
        mark_transport_start(self.db, self.central_submission_context, now)
        remote = super().create(post, due, now)
        remote['id'] = 'fixture-' + post['id']
        self.remote[-1]['id'] = remote['id']
        return remote

    def share_now(self, post, now):
        return {**self.create(post, now, now, immediate=True), '_immediate_delay_seconds': 0, 'shareMode': 'shareNow'}


def fixture_pipeline(db):
    cfg = load(ROOT / 'config/settings.json')
    cfg['sources'] = [SOURCE.copy()]
    cfg['schedule'].update(mode='fixed', daily_target=10, minimum_gap_minutes=45,
        lookahead_hours=3, slots=['16:20', '17:20', '18:20'])
    buffer = CentralFixtureBuffer()
    buffer.db = db
    buffer.channel, buffer._x_account_id = CHANNEL, ACCOUNT
    return Pipeline(cfg, db, NoExternalClient(), NoExternalClient(), buffer, NoExternalClient())


def main(mode):
    db = Database(local_url())
    try:
        pipeline = fixture_pipeline(db)
        if mode in ('seed', 'seed-more'):
            if mode == 'seed':
                control = Control(db)
                config = json.loads(json.dumps(DEFAULT_CONFIG))
                config['automation']['publication_scope'] = 'studio_only'
                before = NOW - timedelta(seconds=1)
                control.set_config(value=config, expected_version=1, operation_id=str(uuid.uuid4()), now=before)
                control.apply_config(version=2, now=before)
                control.set_switch(module='global', paused=False, expected_revision=1,
                                   operation_id=str(uuid.uuid4()), now=before)
                control.set_publication(paused=False, expected_revision=1, operation_id=str(uuid.uuid4()), now=before)
            db.set_paused(False, 'synthetic disposable manual-publication fixture', NOW)
            news = news_fixtures(NOW, batch=int(uuid.uuid4().hex[:6], 16), count=1)
            db.add_news(news, NOW)
            with db.lock() as acquired:
                if not acquired:
                    raise AssertionError('fixture publisher lock unavailable')
                supply = prepare_chat_sources(pipeline, NOW, news_ids=[news[0]['id']])
            brief = db.one('SELECT * FROM xstudio.studio_briefs WHERE source_job_id=?',
                           (supply['source_job_id'],))
            text = ('Atlas 开放了卫星校准记录。我的判断：先看看测量的假设，再读结论，才能判断适用边界。'
                    if mode == 'seed' else 'Atlas 开放了卫星校准记录。我的判断：公开原始材料有助于讨论哪里能复核、哪里还缺证据，不宜直接把摘要当成最终答案。')
            return {'fixture': True, 'brief_id': brief['id'], 'text': text,
                'claims': [{'statement': 'Atlas 开放了卫星校准记录。',
                    'source_id': news[0]['id'], 'quote': news[0]['summary']}],
                'selection': {'title': '开放记录的具体价值', 'content_type': 'ai_news',
                    'news_ids': [news[0]['id']], 'reason': '让读者有具体资料检查测量的假设。'},
                'clock_ms': int(NOW.timestamp() * 1000), 'account_id': ACCOUNT,
                'channel_id': CHANNEL, 'supply': supply}
        if mode == 'consume':
            os.environ['CONTENT_MANUAL_PUBLICATION_ENABLED'] = 'true'
            db.execute('SET ROLE xcontrol_worker')
            control = Control(db)
            if enqueue_confirmed(control, NOW, 2) != 1:
                raise AssertionError('exactly one confirmed fixture required')
            task = control.claim(now=NOW, lease_seconds=300, kinds=['publish_studio'])
            request, _, binding = task_proof(db, task, NOW)
            with db.lock() as acquired:
                if not acquired:
                    raise AssertionError('fixture publisher lock unavailable')
                report = bridge(pipeline, NOW, 'offline-native-pg-manual',
                    publication_slots=(NOW + timedelta(minutes=20),),
                    publication_id=request['id'], central_binding=binding)
            return {'fixture': True, 'report': report, 'publications': 0, 'real_model_calls': 0}
        if mode == 'queue':
            os.environ['CONTENT_MANUAL_PUBLICATION_ENABLED'] = 'true'
            os.environ['CENTRAL_CONTROL_ENABLED'] = 'true'
            db.execute('SET ROLE xcontrol_worker')
            task = db.one("SELECT * FROM xcontrol.central_tasks WHERE kind='publish_studio' AND status='running'")
            task['payload'] = json.loads(task['payload_json'])
            workflow = Workflow(Control(db), pipeline=pipeline, clock=lambda: NOW,
                                environ={'AUTOPOST_ENABLED': 'true', 'CONTENT_MANUAL_PUBLICATION_ENABLED': 'true'})
            report = workflow.execute(task)
            Control(db).finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW, result=report)
            return {'fixture': True, 'report': report,
                'fixture_buffer_writes': pipeline.publisher.create_calls,
                'final_http_inputs_rejected': pipeline.publisher.rejected_inputs,
                'real_publications': 0, 'real_model_calls': 0}
        if mode == 'verify-delivery':
            os.environ['CONTENT_MANUAL_PUBLICATION_ENABLED'] = 'true'
            posts = db.rows("SELECT * FROM posts WHERE review_mode='owner_manual' AND status='queued'")
            if len(posts) != 1:
                raise ValueError('exactly_one_offline_queued_fixture_required')
            post = posts[0]
            db.update_post(post['id'], NOW, status='published', published_at=iso(NOW))
            from xautoposter.publication import publication_for
            wire = publication_for(post)
            remote = {'id': post['buffer_id'], 'channelId': CHANNEL, 'status': 'sent',
                'sentAt': iso(NOW), 'externalLink': 'https://x.com/1234567890/status/1234567890123456789',
                'text': wire['text'], 'metadata': {'__typename': 'TwitterPostMetadata', 'retweet':
                    {'id': wire['quote_id']} if wire['quote_id'] else None}}
            verified = db.record_published_receipt(post['id'], remote, NOW, channel_id=CHANNEL, account_id=ACCOUNT)
            return {'fixture': True, 'synthetic_delivery_receipt': verified,
                    'refresh': refresh_receipts(pipeline, NOW), 'real_publications': 0, 'real_model_calls': 0}
        if mode == 'readback':
            return {'fixture': True, 'drafts': db.rows('SELECT id,current_revision,status,approval_post_id FROM xstudio.studio_drafts'),
                'publications': db.rows('SELECT id,status,result_json FROM xstudio.studio_publications'),
                'posts': db.rows('SELECT id,status,review_mode,quality_score,value_score,buffer_id,due_at FROM posts'),
                'usage_count': db.one('SELECT COUNT(*) n FROM api_usage')['n'], 'pause': db.paused()['paused']}
        raise ValueError('mode_must_be_seed_consume_queue_verify_delivery_or_readback')
    finally:
        db.close()


if __name__ == '__main__':
    print(json.dumps(main(sys.argv[1]), ensure_ascii=False))
