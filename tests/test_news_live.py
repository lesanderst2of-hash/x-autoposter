"""Evidence-to-publication regressions; fixture RSS/API only, never public accounts."""

import copy
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import test_buffer_connection as CONNECT
import test_news_preview as FIX
from test_system import StubHTTP
from xautoposter import news_approval as APPROVAL, news_live as LIVE
from xautoposter.ai import BudgetExceeded, COMPOSE, RANK, validate_schema
from xautoposter.ai_connection import save_key
from xautoposter.buffer_connection import save_credentials
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.news_preview import run_preview
from xautoposter.security import atomic_write, local_file_lock
from xautoposter.transport import RemoteError
from xautoposter.util import digest, iso


class NewsLiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root, self.cfg = Path(self.temp.name), load()
        self.cfg['sources'] = [s for s in self.cfg['sources'] if s['id'] == 'github-changelog']
        self.cfg['sources'][0]['enabled'] = True  # Fictional transport, independent of account coverage.
        self.http, self.rss, self.ai = CONNECT.FakeBuffer(), FIX.PublicRSS(), FIX.NewsAI()
        self.http.on_create = lambda: self.http.posts[-1].update(id='news-fixture-' + str(len(self.http.posts))) if self.http.posts else None
        self.clock_value = FIX.NOW
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.dns = patch('xautoposter.security.public_addresses', return_value=[])
        self.dns.start()
        save_key(FIX.KEY, self.root / '.env')
        save_credentials(self.root / '.env', CONNECT.KEY, 'org-fixture', 'x-fixture')
        self.env_bytes = (self.root / '.env').read_bytes()

    def tearDown(self):
        self.dns.stop()
        self.env.stop()
        self.temp.cleanup()

    def run_news(self, *, paid=True, publish=True, **kwargs):
        return LIVE.run(self.cfg, self.root, paid=paid, publish=publish, http=self.http,
                        source_http=self.rss, ai_http=self.ai, clock=lambda: self.clock_value, **kwargs)

    def approve(self):
        result = run_preview(self.cfg, self.root, paid=True, source_http=self.rss,
                             ai_http=self.ai, clock=lambda: self.clock_value)
        self.assertEqual(result['qualified_posts'], 1, result)
        return result

    def media_source(self):
        image = 'https://cdn.example.com/source-image.png'
        enclosure = ('<enclosure url="' + image + '" type="image/png"/>').encode()
        self.rss = FIX.PublicRSS(FIX.feed().replace(b'</item>', enclosure + b'</item>'))
        self.cfg['editorial']['source_media_permissions'] = [{
            'source_url': 'https://github.blog/changelog/export', 'media_url': image,
            'scope': 'x_attachment', 'basis': 'permission',
            'reference': 'Synthetic fixture authorization; no real attachment rights asserted',
        }]
        return image

    def x_source(self, *, with_media=False):
        if with_media:
            self.media_source()
        self.cfg['sources'][0]['allowed_domains'].append('x.com')
        url = 'https://x.com/i/web/status/2000000000000000001'
        self.rss.body = self.rss.body.replace(b'https://github.blog/changelog/export', url.encode())
        return url

    def submitted_inputs(self):
        return [kwargs['payload']['variables']['input'] for _, kwargs in self.http.calls
                if 'createPost' in kwargs['payload']['query']]

    def ai_db(self):
        return Database('sqlite:///' + str(self.root / 'reports/ai-cost-tests.db'), initialize=False)

    def buffer_db(self):
        return Database('sqlite:///' + str(self.root / 'reports/buffer-live-test.db'), initialize=False)

    def change_receipt(self, change, *, rehash=True):
        db = self.ai_db()
        try:
            row = db.one('SELECT * FROM preview_approvals')
            receipt = json.loads(row['receipt_json'])
            change(receipt)
            data = APPROVAL.encoded(receipt)
            db.execute('UPDATE preview_approvals SET receipt_json=?,receipt_hash=?',
                       (data, digest(data) if rehash else row['receipt_hash']))
        finally:
            db.close()

    def test_full_three_stage_then_one_news_submission_and_repeat_is_readonly(self):
        result = self.run_news()
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertTrue(result['content_approval_verified'])
        self.assertEqual(result['ai_billable_calls'], 3)
        self.assertEqual(result['create_requests_this_execution'], 1)
        self.assertIn('https://github.blog/changelog/export', result['post_text'])
        self.assertFalse(result['automation_enabled'])
        self.assertEqual((self.root / '.env').read_bytes(), self.env_bytes)
        ai_calls, rss_calls = len(self.ai.calls), len(self.rss.calls)
        again = self.run_news()
        self.assertEqual(again['status'], 'scheduled', again)
        self.assertEqual(again['buffer_post_id'], result['buffer_post_id'])
        self.assertEqual(again['create_requests_this_execution'], 0)
        self.assertEqual(again['ai_billable_calls'], 0)
        self.assertEqual((len(self.ai.calls), len(self.rss.calls)), (ai_calls, rss_calls))
        self.assertEqual(self.http.mutations, 1)

    def test_cached_private_approval_media_matches_preview_and_is_submitted_once(self):
        image = self.media_source()
        preview = self.approve()
        self.assertEqual(preview['preview_posts'][0]['media'][0]['url'], image)
        ai_calls = len(self.ai.calls)
        result = self.run_news(paid=False)
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertEqual(result['post_text'], preview['preview_posts'][0]['text'])
        self.assertEqual(result['approval_signature'], preview['batch_signature'])
        self.assertEqual(result['media'], [{'type': 'image', 'url': image,
                                           'source_url': 'https://github.blog/changelog/export'}])
        self.assertEqual(result['media_delivery'], {'status': 'attached'})
        self.assertEqual(self.submitted_inputs()[0]['assets'], [{'image': {'url': image}}])
        self.assertEqual(result['create_requests_this_execution'], 1)
        self.assertEqual(result['maximum_create_requests'], 2)
        self.assertEqual(len(self.ai.calls), ai_calls)
        self.assertEqual(self.run_news()['create_requests_this_execution'], 0)
        self.assertEqual(self.http.mutations, 1)

    def test_approved_x_source_is_a_native_quote_with_durable_comment_and_source_id(self):
        url = self.x_source()
        preview = self.approve()
        _, approved = APPROVAL.load(self.root, self.cfg, FIX.NOW)
        original = copy.deepcopy(approved)
        assign_id = self.http.on_create

        def verify_durable_submission():
            db = self.buffer_db()
            try:
                row = db.one('SELECT * FROM buffer_connectivity_tests')
                self.assertEqual(row['status'], 'sending')
                self.assertEqual(row['text'], FIX.BODY)
                self.assertEqual(row['quote_id'], '2000000000000000001')
            finally:
                db.close()
            assign_id()

        self.http.on_create = verify_durable_submission
        result = self.run_news(paid=False)
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertEqual(result['post_text'], FIX.BODY)
        self.assertEqual(result['quote_source_url'], url)
        self.assertEqual(result['quote_id'], '2000000000000000001')
        request, = self.submitted_inputs()
        self.assertEqual(request['text'], FIX.BODY)
        self.assertEqual(request['metadata']['twitter']['retweet'],
                         {'id': result['quote_id'], 'comment': FIX.BODY})
        self.assertEqual(request['assets'], [])
        self.assertEqual(result['maximum_create_requests'], 1)
        self.assertEqual(result['create_requests_this_execution'], 1)
        _, unchanged = APPROVAL.load(self.root, self.cfg, FIX.NOW)
        self.assertEqual(unchanged, original)
        self.assertEqual(unchanged['text'], preview['preview_posts'][0]['text'])
        self.assertIn(url, unchanged['text'])
        again = self.run_news(paid=False)
        self.assertEqual(again['status'], 'scheduled', again)
        self.assertEqual(again['post_text'], FIX.BODY)
        self.assertEqual(again['quote_source_url'], url)
        self.assertEqual(again['create_requests_this_execution'], 0)
        self.assertEqual(self.http.mutations, 1)

    def test_native_quote_uses_original_post_media_without_attachment_retry(self):
        self.x_source(with_media=True)
        result = self.run_news()
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertIn('quote_id', result)
        self.assertNotIn('media', result)
        self.assertNotIn('media_delivery', result)
        self.assertEqual(self.submitted_inputs()[0]['assets'], [])
        self.assertEqual(result['maximum_create_requests'], 1)
        self.assertEqual(result['create_requests_this_execution'], 1)

    def test_quote_preview_shows_actual_comment_and_source_without_creating(self):
        url = self.x_source()
        result = self.run_news(publish=False)
        self.assertEqual(result['status'], 'approved_preview_only', result)
        self.assertEqual(result['post_text'], FIX.BODY)
        self.assertEqual(result['quote_source_url'], url)
        self.assertEqual(self.http.mutations, 0)
        LIVE.save_report(self.root, result)
        report = (self.root / 'reports/news-live-test.txt').read_text()
        self.assertIn('引用原帖：' + url, report)

    def test_native_quote_timeout_recovers_without_approval_or_second_create(self):
        url = self.x_source()
        self.http.fail_mutation, self.http.accept_before_timeout = True, True
        first = self.run_news()
        self.assertEqual(first['status'], 'delivery_unconfirmed', first)
        calls = (len(self.ai.calls), len(self.rss.calls))
        with patch.object(LIVE, 'load_approval', side_effect=AssertionError('must recover from ledger')):
            recovered = self.run_news(paid=False)
        self.assertEqual(recovered['status'], 'scheduled', recovered)
        self.assertTrue(recovered['reconciled_without_resend'])
        self.assertEqual(recovered['post_text'], FIX.BODY)
        self.assertEqual(recovered['quote_source_url'], url)
        self.assertEqual(recovered['create_requests_this_execution'], 0)
        self.assertEqual((len(self.ai.calls), len(self.rss.calls)), calls)
        self.assertEqual(self.http.mutations, 1)

    def test_uncertain_quote_requires_matching_original_post_and_never_resends(self):
        self.x_source()
        self.http.fail_mutation, self.http.accept_before_timeout = True, True
        self.assertEqual(self.run_news()['status'], 'delivery_unconfirmed')
        for metadata in (None, {'retweet': {'id': '2000000000000000002'}}):
            with self.subTest(metadata=metadata):
                self.http.posts[0]['metadata'] = metadata
                recovered = self.run_news()
                self.assertEqual(recovered['status'], 'delivery_unconfirmed', recovered)
                self.assertEqual(recovered['candidate_matches'], 0)
                self.assertEqual(recovered['create_requests_this_execution'], 0)
                self.assertEqual(self.http.mutations, 1)

    def test_existing_native_quote_blocks_duplicate_source_without_visible_url(self):
        self.x_source()
        self.http.posts = [{'id': 'manual', 'channelId': 'x-fixture', 'text': 'Other commentary',
                            'metadata': {'retweet': {'id': '2000000000000000001'}},
                            'status': 'sent', 'sentAt': iso(FIX.NOW - timedelta(hours=2)),
                            'dueAt': iso(FIX.NOW - timedelta(hours=2)), 'createdAt': iso(FIX.NOW - timedelta(hours=3))}]
        result = self.run_news()
        self.assertEqual(result['error_code'], 'source_already_in_buffer', result)
        self.assertEqual(self.http.mutations, 0)

    def test_existing_x_url_alias_blocks_same_source_id(self):
        self.x_source()
        self.http.posts = [{'id': 'manual', 'channelId': 'x-fixture',
                            'text': 'Other commentary\nhttps://twitter.com/source/status/2000000000000000001',
                            'status': 'sent', 'sentAt': iso(FIX.NOW - timedelta(hours=2)),
                            'dueAt': iso(FIX.NOW - timedelta(hours=2)), 'createdAt': iso(FIX.NOW - timedelta(hours=3))}]
        result = self.run_news()
        self.assertEqual(result['error_code'], 'source_already_in_buffer', result)
        self.assertEqual(self.http.mutations, 0)

    def test_editable_preview_media_cannot_replace_privately_approved_source_assets(self):
        image = self.media_source()
        approved = self.approve()
        atomic_write(self.root / 'reports/news-preview.json', json.dumps({
            'status': 'completed', 'batch_signature': approved['batch_signature'],
            'preview_posts': [{'text': approved['preview_posts'][0]['text'],
                               'media': [{'type': 'image', 'url': 'https://unrelated.example/fake.png',
                                          'source_url': 'https://github.blog/changelog/export'}]}],
        }))
        result = self.run_news(paid=False)
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertEqual(self.submitted_inputs()[0]['assets'], [{'image': {'url': image}}])
        self.assertNotIn('unrelated.example', json.dumps(result))

    def test_definite_media_rejection_allows_only_one_identical_text_correction(self):
        self.media_source()
        original = self.http.json

        def reject_media(url, **kwargs):
            payload = kwargs['payload']
            if 'createPost' in payload['query'] and payload['variables']['input']['assets']:
                self.http.calls.append((url, kwargs))
                return {'data': {'createPost': {'__typename': 'InvalidInputError',
                                               'message': 'Unable to fetch image dimensions'}}}, {}
            return original(url, **kwargs)

        with patch.object(self.http, 'json', side_effect=reject_media):
            result = self.run_news()
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertEqual(result['maximum_new_news_posts_per_channel'], 1)
        self.assertEqual(result['maximum_create_requests'], 2)
        self.assertEqual(result['create_requests_this_execution'], 2)
        self.assertEqual(result['media_delivery'], {'status': 'text_fallback', 'reason': 'media_rejected'})
        first, fallback = self.submitted_inputs()
        self.assertTrue(first['assets'])
        self.assertEqual({**first, 'assets': []}, fallback)
        self.assertEqual(len(self.http.posts), 1)
        again = self.run_news()
        self.assertEqual(again['buffer_post_id'], result['buffer_post_id'])
        self.assertEqual(again['create_requests_this_execution'], 0)
        self.assertEqual(self.http.mutations, 2)

    def test_media_timeout_never_grants_a_second_create_and_recovers_readonly(self):
        self.media_source()
        self.http.fail_mutation, self.http.accept_before_timeout = True, True
        first = self.run_news()
        self.assertEqual(first['status'], 'delivery_unconfirmed', first)
        self.assertEqual(first['create_requests_this_execution'], 1)
        self.assertTrue(self.submitted_inputs()[0]['assets'])
        ai_calls, rss_calls = len(self.ai.calls), len(self.rss.calls)
        recovered = self.run_news()
        self.assertEqual(recovered['status'], 'scheduled', recovered)
        self.assertTrue(recovered['reconciled_without_resend'])
        self.assertEqual(recovered['create_requests_this_execution'], 0)
        self.assertEqual((len(self.ai.calls), len(self.rss.calls)), (ai_calls, rss_calls))
        self.assertEqual(self.http.mutations, 1)

    def test_source_media_flag_off_keeps_the_one_request_text_path(self):
        self.media_source()
        self.cfg['editorial']['include_source_media'] = False
        result = self.run_news()
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertNotIn('media', result)
        self.assertEqual(self.submitted_inputs()[0]['assets'], [])
        self.assertEqual(result['maximum_create_requests'], 1)
        self.assertEqual(result['create_requests_this_execution'], 1)

    def test_known_news_sent_after_publish_now_reconciles_without_ai_or_resend(self):
        scheduled = self.run_news()
        self.assertEqual(scheduled["status"], "scheduled", scheduled)
        remote_due = FIX.NOW + timedelta(minutes=1)
        sent_at = remote_due + timedelta(seconds=15)
        self.http.posts[0].update(status="sent", dueAt=iso(remote_due), sentAt=iso(sent_at))
        ai_calls, rss_calls = len(self.ai.calls), len(self.rss.calls)
        result = self.run_news(paid=False, publish=False)
        self.assertEqual(result["status"], "sent", result)
        self.assertTrue(result["publication_confirmed_by_buffer"])
        self.assertEqual(result["scheduled_at_utc"], scheduled["scheduled_at_utc"])
        self.assertEqual(result["remote_due_at_utc"], iso(remote_due))
        self.assertEqual(result["sent_at_utc"], iso(sent_at))
        self.assertEqual(result["create_requests_this_execution"], 0)
        self.assertEqual(result["ai_billable_calls"], 0)
        self.assertEqual((len(self.ai.calls), len(self.rss.calls)), (ai_calls, rss_calls))
        self.assertEqual(self.http.mutations, 1)

    def test_public_json_approval_is_validated_and_only_one_post_is_created(self):
        self.cfg["sources"] = [FIX.public_json_source(self.cfg["sources"][0])]
        self.rss = FIX.PublicJSON()
        result = self.run_news()
        self.assertEqual(result["status"], "scheduled", result)
        self.assertTrue(result["content_approval_verified"])
        self.assertEqual(result["ai_billable_calls"], 3)
        self.assertEqual(self.http.mutations, 1)
        again = self.run_news()
        self.assertEqual(again["buffer_post_id"], result["buffer_post_id"])
        self.assertEqual(again["ai_billable_calls"], 0)
        self.assertEqual(self.http.mutations, 1)

    def test_default_mode_checks_sources_without_ai_or_create(self):
        result = self.run_news(paid=False, publish=False)
        self.assertEqual(result['status'], 'preflight_only', result)
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.http.mutations, 0)
        self.assertFalse(result['openai_accessed'])
        self.assertFalse((self.root / 'reports/ai-cost-tests.db').exists())

    def test_preview_only_then_publish_cached_approval_without_another_ai_call(self):
        result = self.run_news(publish=False)
        self.assertEqual(result['status'], 'approved_preview_only', result)
        self.assertEqual(self.http.mutations, 0)
        count = len(self.ai.calls)
        result = self.run_news(paid=False)
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertEqual(len(self.ai.calls), count)
        self.assertEqual(result['ai_billable_calls'], 0)

    def test_no_recent_sources_costs_zero_and_creates_no_post(self):
        self.rss = FIX.PublicRSS(FIX.feed(now=FIX.NOW - timedelta(hours=19)))
        result = self.run_news()
        self.assertEqual(result['status'], 'news_not_approved', result)
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.http.mutations, 0)

    def test_budget_stop_is_retained_without_creating_or_raising_caps(self):
        self.cfg['ai']['budget_limits_enabled'] = True
        original = copy.deepcopy(self.cfg)
        self.cfg['ai']['daily_budget_usd'] = 0.001
        result = self.run_news()
        self.assertEqual(result['status'], 'news_not_approved', result)
        self.assertEqual(result['preview']['status'], 'budget_or_lock_blocked')
        self.assertEqual(self.http.mutations, 0)
        self.assertFalse(any('/responses' in u for u, _ in self.ai.calls))
        self.assertEqual(self.cfg['ai']['daily_budget_usd'], 0.001)
        self.assertEqual(self.cfg['ai']['monthly_budget_usd'], original['ai']['monthly_budget_usd'])

    def test_audit_rejection_saves_no_receipt_and_creates_no_post(self):
        self.ai = FIX.NewsAI(rejected=True)
        result = self.run_news()
        self.assertEqual(result['status'], 'news_not_approved', result)
        self.assertNotIn('post_text', result)
        db = self.ai_db()
        try:
            self.assertEqual(db.rows('SELECT * FROM preview_approvals'), [])
        finally:
            db.close()
        self.assertEqual(self.http.mutations, 0)

    def test_duplicate_audit_reviews_fail_closed(self):
        self.ai = FIX.NewsAI(duplicate_reviews=True)
        self.assertEqual(self.run_news()['status'], 'news_not_approved')
        self.assertEqual(self.http.mutations, 0)

    def test_political_content_is_excluded_before_ai(self):
        self.rss = FIX.PublicRSS(FIX.feed(title='中国政治', summary='中国政治 ' + FIX.SUMMARY))
        self.assertEqual(self.run_news()['status'], 'news_not_approved')
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.http.mutations, 0)

    def test_paused_queue_blocks_before_source_or_ai_and_never_unpauses(self):
        self.http.paused = True
        result = self.run_news()
        self.assertEqual(result['error_code'], 'queue_paused')
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.rss.calls, [])
        self.assertEqual(self.http.mutations, 0)

    def fill_queue(self):
        self.http.posts = [{'id': 'busy-' + str(i), 'channelId': 'x-fixture', 'text': 'different-' + str(i),
                            'status': 'scheduled', 'dueAt': iso(FIX.NOW + timedelta(days=1, minutes=i)),
                            'createdAt': iso(FIX.NOW), 'sentAt': None} for i in range(10)]

    def test_full_queue_blocks_before_ai(self):
        self.fill_queue()
        self.assertEqual(self.run_news()['status'], 'queue_or_daily_limit')
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.rss.calls, [])
        self.assertEqual(self.http.mutations, 0)

    def test_daily_limit_blocks_before_ai(self):
        self.http.at_limit = True
        result = self.run_news()
        self.assertEqual(result['error_code'], 'no_fresh_available_slot')
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.http.mutations, 0)

    def test_queue_fills_during_ai_then_cached_approval_is_reused(self):
        self.ai = FIX.NewsAI(on_audit=self.fill_queue)
        result = self.run_news()
        self.assertEqual(result['status'], 'queue_or_daily_limit', result)
        calls = len(self.ai.calls)
        self.http.posts = []
        result = self.run_news()
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertEqual(len(self.ai.calls), calls)
        self.assertEqual(result['ai_billable_calls'], 0)

    def test_queue_pauses_during_ai_and_cached_post_is_not_created(self):
        self.ai = FIX.NewsAI(on_audit=lambda: setattr(self.http, 'paused', True))
        result = self.run_news()
        self.assertEqual(result['error_code'], 'queue_paused')
        self.assertEqual(self.http.mutations, 0)
        self.assertTrue(result['content_approval_verified'])

    def test_planned_slot_must_also_be_within_source_age_limit(self):
        self.rss = FIX.PublicRSS(FIX.feed(now=FIX.NOW - timedelta(hours=16.5)))
        self.cfg['schedule']['lead_minutes'] = 120
        result = self.run_news()
        self.assertEqual(result['error_code'], 'no_fresh_available_slot', result)
        self.assertEqual(self.http.mutations, 0)

    def test_remote_source_url_duplicate_blocks_publication(self):
        self.http.posts = [{'id': 'manual', 'channelId': 'x-fixture', 'text': '其他正文\nhttps://github.blog/changelog/export?utm_source=test',
                            'status': 'sent', 'sentAt': iso(FIX.NOW - timedelta(hours=2)),
                            'dueAt': iso(FIX.NOW - timedelta(hours=2)), 'createdAt': iso(FIX.NOW - timedelta(hours=3))}]
        result = self.run_news()
        self.assertEqual(result['error_code'], 'source_already_in_buffer', result)
        self.assertEqual(self.http.mutations, 0)

    def test_remote_text_duplicate_blocks_even_without_same_link(self):
        self.http.posts = [{'id': 'manual', 'channelId': 'x-fixture', 'text': FIX.BODY,
                            'status': 'sent', 'sentAt': iso(FIX.NOW - timedelta(hours=2)),
                            'dueAt': iso(FIX.NOW - timedelta(hours=2)), 'createdAt': iso(FIX.NOW - timedelta(hours=3))}]
        result = self.run_news()
        self.assertEqual(result['error_code'], 'text_already_in_buffer', result)
        self.assertEqual(self.http.mutations, 0)

    def test_recent_post_gap_is_respected(self):
        self.http.posts = [{'id': 'manual', 'channelId': 'x-fixture', 'text': ' unrelated previous post ',
                            'status': 'sent', 'sentAt': iso(FIX.NOW), 'dueAt': iso(FIX.NOW), 'createdAt': iso(FIX.NOW)}]
        result = self.run_news()
        self.assertEqual(result['status'], 'scheduled', result)
        due = APPROVAL.parse_date(result['scheduled_at_utc'])
        self.assertGreaterEqual((due - FIX.NOW).total_seconds(), 45 * 60)

    def test_accepted_timeout_recovers_readonly_without_ai_or_second_create(self):
        self.http.fail_mutation, self.http.accept_before_timeout = True, True
        first = self.run_news()
        self.assertEqual(first['status'], 'delivery_unconfirmed', first)
        calls = len(self.ai.calls)
        result = self.run_news()
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertTrue(result['reconciled_without_resend'])
        self.assertEqual(len(self.ai.calls), calls)
        self.assertEqual(self.http.mutations, 1)
        self.assertEqual(result['create_requests_this_execution'], 0)

    def test_unaccepted_timeout_remains_unknown_without_resend_or_ai(self):
        self.http.fail_mutation = True
        self.assertEqual(self.run_news()['status'], 'delivery_unconfirmed')
        calls = len(self.ai.calls)
        again = self.run_news()
        self.assertEqual(again['status'], 'delivery_unconfirmed')
        self.assertEqual(self.http.mutations, 1)
        self.assertEqual(len(self.ai.calls), calls)

    def test_multiple_remote_matches_are_not_bound_or_recreated(self):
        self.http.fail_mutation, self.http.accept_before_timeout, self.http.duplicate_recovery = True, True, True
        self.run_news()
        result = self.run_news()
        self.assertEqual(result['status'], 'delivery_unconfirmed')
        self.assertEqual(result['candidate_matches'], 2)
        self.assertEqual(self.http.mutations, 1)

    def test_interrupt_after_acceptance_keeps_sending_and_recovers_without_ai(self):
        assign = self.http.on_create

        def interrupt():
            assign()
            raise KeyboardInterrupt()

        self.http.on_create = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_news()
        calls = len(self.ai.calls)
        self.http.on_create = assign
        result = self.run_news()
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertEqual(self.http.mutations, 1)
        self.assertEqual(len(self.ai.calls), calls)

    def test_local_record_failure_after_acceptance_is_reconciled(self):
        with patch('xautoposter.news_live.record_remote', side_effect=sqlite3.OperationalError('private fixture')):
            result = self.run_news()
        self.assertEqual(result['status'], 'delivery_unconfirmed')
        self.assertEqual(self.run_news()['status'], 'scheduled')
        self.assertEqual(self.http.mutations, 1)

    def test_malformed_success_is_reconciled_and_not_created_twice(self):
        self.http.bad_success = True
        self.assertEqual(self.run_news()['status'], 'delivery_unconfirmed')
        self.assertEqual(self.run_news()['status'], 'scheduled')
        self.assertEqual(self.http.mutations, 1)

    def test_sent_status_is_confirmed_without_another_create(self):
        self.run_news()
        self.http.posts[0].update(status='sent', sentAt=iso(FIX.NOW))
        result = self.run_news()
        self.assertEqual(result['status'], 'sent')
        self.assertTrue(result['publication_confirmed_by_buffer'])
        self.assertEqual(self.http.mutations, 1)

    def test_failed_existing_post_is_never_automatically_recreated(self):
        self.run_news()
        self.http.posts[0]['status'] = 'error'
        result = self.run_news()
        self.assertEqual(result['status'], 'error')
        self.assertEqual(self.http.mutations, 1)

    def test_ai_timeout_stops_publication_and_next_ai_request(self):
        self.ai = FIX.NewsAI(fail='audit')
        first = self.run_news()
        self.assertEqual(first['status'], 'news_not_approved')
        calls = len(self.ai.calls)
        second = self.run_news()
        self.assertEqual(second['status'], 'approval_or_preflight_blocked')
        self.assertEqual(second['error_code'], 'unresolved_ai_usage')
        self.assertEqual(len(self.ai.calls), calls)
        self.assertEqual(self.http.mutations, 0)

    def test_task_lock_blocks_sources_ai_and_buffer_requests(self):
        (self.root / 'reports').mkdir(exist_ok=True)
        with local_file_lock(self.root / 'reports/buffer-live-test.lock'):
            result = self.run_news()
        self.assertEqual(result['status'], 'request_budget_or_lock_blocked')
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.rss.calls, [])

    def test_feedback_json_cannot_authorize_or_supply_publication_text(self):
        (self.root / 'reports').mkdir(exist_ok=True)
        atomic_write(self.root / 'reports/news-preview.json', json.dumps({'status': 'completed', 'qualified_posts': 1,
                                                                       'preview_posts': [{'text': 'FORGED PUBLIC TEXT'}]}))
        result = self.run_news(paid=False)
        self.assertEqual(result['status'], 'preflight_only')
        self.assertEqual(self.http.mutations, 0)
        self.assertNotIn('FORGED', json.dumps(result))

    def test_private_approval_has_no_freeform_reason_or_secret_and_is_reproducible(self):
        result = self.approve()
        receipt, draft = APPROVAL.load(self.root, self.cfg, FIX.NOW, signature=result['batch_signature'])
        self.assertEqual(receipt['review']['reason'], '')
        self.assertNotIn(FIX.KEY, APPROVAL.encoded(receipt))
        self.assertEqual(draft['text'], result['preview_posts'][0]['text'])
        self.assertEqual(draft['content_type'], 'hot_take')
        self.assertEqual(draft['cluster']['content_type'], 'hot_take')

    def test_invalid_receipt_categories_do_not_authorize_ai_or_publication(self):
        result = self.approve()
        receipt, _ = APPROVAL.load(self.root, self.cfg, FIX.NOW,
                                   signature=result['batch_signature'])
        calls = len(self.ai.calls)
        for category in ('tool_share', 'question', '', None, True, ['hot_take']):
            with self.subTest(category=category):
                changed = copy.deepcopy(receipt)
                changed['draft']['content_type'] = category
                changed['draft']['cluster']['content_type'] = category
                with self.assertRaises(APPROVAL.ApprovalError) as error:
                    APPROVAL.validate(changed, self.cfg, FIX.NOW)
                self.assertEqual(error.exception.reason, 'invalid_approval')
        self.change_receipt(lambda r: r['draft'].update(content_type='tool_share'))
        blocked = self.run_news(paid=False)
        self.assertEqual(blocked['error_code'], 'invalid_approval')
        self.assertEqual(len(self.ai.calls), calls)
        self.assertEqual(self.http.mutations, 0)

    def test_receipt_draft_and_cluster_unknown_keys_or_partial_categories_fail_closed(self):
        result = self.approve()
        receipt, _ = APPROVAL.load(self.root, self.cfg, FIX.NOW,
                                   signature=result['batch_signature'])
        for legacy in (False, True):
            for target in ('draft', 'cluster'):
                with self.subTest(legacy=legacy, target=target):
                    changed = copy.deepcopy(receipt)
                    if legacy:
                        changed['draft'].pop('content_type')
                        changed['draft']['cluster'].pop('content_type')
                    record = changed['draft'] if target == 'draft' else changed['draft']['cluster']
                    record['unknown_field'] = 'must not be ignored'
                    with self.assertRaises(APPROVAL.ApprovalError) as error:
                        APPROVAL.validate(changed, self.cfg, FIX.NOW)
                    self.assertEqual(error.exception.reason, 'invalid_draft')
        for target in ('draft', 'cluster'):
            with self.subTest(partial_category=target):
                changed = copy.deepcopy(receipt)
                record = changed['draft'] if target == 'draft' else changed['draft']['cluster']
                record.pop('content_type')
                with self.assertRaises(APPROVAL.ApprovalError) as error:
                    APPROVAL.validate(changed, self.cfg, FIX.NOW)
                self.assertEqual(error.exception.reason, 'invalid_draft')
        self.assertEqual(self.http.mutations, 0)

    def test_rank_and_compose_receipt_categories_must_match(self):
        self.approve()
        calls = len(self.ai.calls)
        self.change_receipt(lambda r: r['draft'].update(content_type='ai_news'))
        result = self.run_news(paid=False)
        self.assertEqual(result['error_code'], 'content_type_mismatch')
        self.assertEqual(len(self.ai.calls), calls)
        self.assertEqual(self.http.mutations, 0)

    def test_quote_purpose_requires_an_actual_native_quote(self):
        self.approve()
        calls = len(self.ai.calls)

        def quote_purpose(receipt):
            receipt['draft']['content_type'] = 'quote'
            receipt['draft']['cluster']['content_type'] = 'quote'

        self.change_receipt(quote_purpose)
        result = self.run_news(paid=False)
        self.assertEqual(result['error_code'], 'native_quote_required')
        self.assertEqual(len(self.ai.calls), calls)
        self.assertEqual(self.http.mutations, 0)

    def test_valid_quote_purpose_preserves_verified_native_publication(self):
        url = self.x_source()
        self.approve()

        def quote_purpose(receipt):
            receipt['draft']['content_type'] = 'quote'
            receipt['draft']['cluster']['content_type'] = 'quote'

        self.change_receipt(quote_purpose)
        calls = len(self.ai.calls)
        result = self.run_news(paid=False)
        self.assertEqual(result['status'], 'scheduled', result)
        self.assertEqual(result['quote_source_url'], url)
        # Reading this old private receipt must not mutate shared new schemas.
        receipt, _ = APPROVAL.load(self.root, self.cfg, FIX.NOW)
        for schema, raw in ((RANK['properties']['clusters']['items'], receipt['draft']['cluster']),
                            (COMPOSE['properties']['posts']['items'], receipt['draft'])):
            with self.assertRaises(ValueError):
                validate_schema({key: raw[key] for key in schema['required']}, schema)
        self.assertEqual(len(self.ai.calls), calls)
        self.assertEqual(self.http.mutations, 1)

    def test_legacy_uncategorized_receipt_publishes_once_without_new_ai(self):
        self.approve()

        def legacy_draft(receipt):
            receipt['draft'].pop('content_type')
            receipt['draft']['cluster'].pop('content_type')

        self.change_receipt(legacy_draft)
        calls = len(self.ai.calls)
        receipt, draft = APPROVAL.load(self.root, self.cfg, FIX.NOW)
        self.assertNotIn('content_type', draft)
        self.assertNotIn('content_type', draft['cluster'])
        first = self.run_news(paid=False)
        self.assertEqual(first['status'], 'scheduled', first)
        self.assertEqual(first['post_text'], draft['text'])
        again = self.run_news(paid=False)
        self.assertEqual(again['buffer_post_id'], first['buffer_post_id'])
        self.assertEqual(again['create_requests_this_execution'], 0)
        self.assertEqual(len(self.ai.calls), calls)
        self.assertEqual(self.http.mutations, 1)

    def test_writing_upgrade_keeps_legacy_and_prior_writer_receipts_valid(self):
        for legacy in (True, False):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as directory:
                original_root = self.root
                self.root = Path(directory)
                save_key(FIX.KEY, self.root / '.env')
                try:
                    with patch.object(FIX.PREVIEW, 'WRITING_VERSION', 'fixture-writer-old'):
                        if legacy:
                            with patch.object(FIX.PREVIEW, 'news_signature', side_effect=FIX.PREVIEW.source_signature):
                                result = self.approve()
                        else:
                            result = self.approve()
                    # Historical receipts predate category fields in both AI stages.
                    self.change_receipt(lambda r: (r['draft'].pop('content_type'),
                                                  r['draft']['cluster'].pop('content_type')))
                    before, draft = APPROVAL.load(self.root, self.cfg, FIX.NOW,
                                                  signature=result['batch_signature'])
                    policy = APPROVAL.policy_fingerprint(self.cfg)
                    ai_calls = len(self.ai.calls)
                    with patch.object(FIX.PREVIEW, 'WRITING_VERSION', 'fixture-writer-new'):
                        after, checked = APPROVAL.load(self.root, self.cfg, FIX.NOW,
                                                       signature=result['batch_signature'])
                    self.assertEqual(after, before)
                    self.assertEqual(checked, draft)
                    self.assertEqual(APPROVAL.policy_fingerprint(self.cfg), policy)
                    self.assertEqual(len(self.ai.calls), ai_calls)
                    self.assertEqual(self.http.mutations, 0)
                finally:
                    self.root = original_root

    def test_receipt_writer_prefix_cannot_hide_changed_sources_or_invalid_signatures(self):
        result = self.approve()
        receipt, _ = APPROVAL.load(self.root, self.cfg, FIX.NOW,
                                   signature=result['batch_signature'])
        source_digest = FIX.PREVIEW.source_signature(receipt['news'], self.cfg)
        invalid = [None, ':' + source_digest, 'writer::' + source_digest,
                   'Bad-writer:' + source_digest, 'bad_writer:' + source_digest,
                   'a' * 65 + ':' + source_digest, 'writer:' + source_digest + '\n',
                   'writer:' + '0' * 64]
        for signature in invalid:
            with self.subTest(signature=signature):
                changed = {**receipt, 'signature': signature}
                with self.assertRaises(APPROVAL.ApprovalError) as error:
                    APPROVAL.validate(changed, self.cfg, FIX.NOW)
                self.assertEqual(error.exception.reason, 'source_signature_changed')
        for signature in (source_digest, 'prior-writer:' + source_digest):
            with self.subTest(changed_sources=signature):
                changed = copy.deepcopy(receipt)
                changed['signature'] = signature
                changed['news'][0]['summary'] += ' A changed source statement.'
                with self.assertRaises(APPROVAL.ApprovalError) as error:
                    APPROVAL.validate(changed, self.cfg, FIX.NOW)
                self.assertEqual(error.exception.reason, 'source_signature_changed')
        # Even a syntactically valid prefix change cannot bypass stored receipt integrity.
        self.change_receipt(lambda r: r.update(signature='another-writer:' + source_digest), rehash=False)
        with self.assertRaises(APPROVAL.ApprovalError) as error:
            APPROVAL.load(self.root, self.cfg, FIX.NOW, signature=result['batch_signature'])
        self.assertEqual(error.exception.reason, 'approval_integrity')
        self.assertEqual(self.http.mutations, 0)

    def test_receipt_hash_change_is_rejected_without_ai_or_create(self):
        self.approve()
        self.change_receipt(lambda r: r['draft'].update(text='tampered'), rehash=False)
        result = self.run_news()
        self.assertEqual(result['error_code'], 'approval_integrity')
        self.assertEqual(self.http.mutations, 0)

    def test_receipt_semantics_are_rechecked_even_if_hash_was_changed(self):
        self.approve()
        self.change_receipt(lambda r: r['draft'].update(text='tampered'))
        result = self.run_news()
        self.assertEqual(result['error_code'], 'public_text_changed')
        self.assertEqual(self.http.mutations, 0)

    def test_review_boolean_types_are_strictly_validated(self):
        self.approve()
        self.change_receipt(lambda r: r['review'].update(safe='true'))
        self.assertEqual(self.run_news()['error_code'], 'invalid_approval')
        self.assertEqual(self.http.mutations, 0)

    def test_unconfirmed_audit_usage_cannot_support_publication(self):
        self.approve()
        db = self.ai_db()
        try:
            db.execute("UPDATE api_usage SET result='rejected' WHERE stage='audit'")
        finally:
            db.close()
        result = self.run_news()
        self.assertEqual(result['error_code'], 'audit_usage_not_confirmed')
        self.assertEqual(self.http.mutations, 0)

    def test_other_unresolved_ai_usage_blocks_even_cached_approved_content(self):
        self.approve()
        db = self.ai_db()
        try:
            db.reserve_api('openai', 'another-test', 'gpt-6.1-sol', 0.01, FIX.NOW)
        finally:
            db.close()
        result = self.run_news()
        self.assertEqual(result['error_code'], 'unresolved_ai_usage')
        self.assertEqual(self.http.mutations, 0)

    def test_policy_change_does_not_publish_old_receipt(self):
        self.approve()
        self.cfg['editorial']['blocked_terms'] = ['GitHub']
        result = self.run_news(paid=False)
        self.assertEqual(result['status'], 'preflight_only')
        self.assertEqual(self.http.mutations, 0)

    def test_source_change_or_expired_receipt_is_not_published(self):
        self.approve()
        self.clock_value += timedelta(hours=19)
        result = self.run_news()
        self.assertEqual(result['status'], 'news_not_approved')
        self.assertEqual(self.http.mutations, 0)

    def test_private_ledger_symlinks_and_permissions_are_refused(self):
        self.approve()
        path = self.root / 'reports/ai-cost-tests.db'
        if os.name != 'nt':
            path.chmod(0o644)
            result = self.run_news()
            self.assertEqual(result['error_code'], 'ledger_permissions')
            self.assertEqual(self.http.mutations, 0)
            path.chmod(0o600)
        moved = self.root / 'private-original.db'
        path.rename(moved)
        path.symlink_to(moved)
        with self.assertRaises(APPROVAL.ApprovalError):
            APPROVAL.load(self.root, self.cfg, FIX.NOW)

    def test_final_approval_detects_receipt_change_after_queue_refresh(self):
        self.approve()
        original, refreshes = self.http.json, []

        def response(url, **kwargs):
            data, headers = original(url, **kwargs)
            if 'posts(input' in kwargs['payload']['query']:
                refreshes.append(1)
                if len(refreshes) == 4:
                    self.change_receipt(lambda r: r['review'].update(safe=False))
            return data, headers

        with patch.object(self.http, 'json', side_effect=response):
            result = self.run_news()
        self.assertEqual(result['error_code'], 'audit_not_passed', result)
        self.assertEqual(self.http.mutations, 0)

    def test_reports_are_private_and_do_not_contain_keys_or_remote_error_text(self):
        result = self.run_news()
        LIVE.save_report(self.root, result)
        for name in ('news-live-test.json', 'news-live-test.txt', 'buffer-live-test.db', 'ai-cost-tests.db'):
            if os.name != "nt":
                self.assertEqual((self.root / 'reports' / name).stat().st_mode & 0o777, 0o600)
        data = (self.root / 'reports/news-live-test.json').read_text()
        self.assertNotIn(FIX.KEY, data)
        self.assertNotIn(CONNECT.KEY, data)
        self.assertEqual((self.root / '.env').read_bytes(), self.env_bytes)

    def test_remote_error_during_preflight_is_safe_and_has_no_ai_cost(self):
        with patch.object(self.http, 'json', side_effect=RemoteError(CONNECT.KEY, 403)):
            result = self.run_news()
        self.assertEqual(result['status'], 'connection_failed')
        self.assertNotIn(CONNECT.KEY, json.dumps(result))
        self.assertEqual(self.ai.calls, [])

    def test_changed_configuration_during_ai_blocks_publication(self):
        path = self.root / "config/settings.json"
        atomic_write(path, json.dumps(self.cfg))

        def change():
            edited = copy.deepcopy(self.cfg)
            edited["editorial"]["blocked_terms"] = ["GitHub"]
            atomic_write(path, json.dumps(edited))

        self.ai = FIX.NewsAI(on_audit=change)
        result = self.run_news()
        self.assertEqual(result["error_code"], "configuration_changed_during_test", result)
        self.assertEqual(self.http.mutations, 0)

    def test_changed_buffer_credentials_during_ai_block_publication(self):
        self.ai = FIX.NewsAI(on_audit=lambda: save_credentials(self.root / ".env", CONNECT.KEY,
                                                              "org-fixture", "different-x"))
        result = self.run_news()
        self.assertEqual(result["error_code"], "credentials_changed_during_test", result)
        self.assertEqual(self.http.mutations, 0)

    def test_definitive_rejection_retry_reuses_approved_news_without_ai(self):
        self.http.reject = True
        first = self.run_news()
        self.assertEqual(first["status"], "definitively_rejected", first)
        self.assertEqual(self.http.posts, [])
        count = len(self.ai.calls)
        self.http.reject = False
        result = self.run_news()
        self.assertEqual(result["status"], "scheduled", result)
        self.assertEqual(len(self.ai.calls), count)
        self.assertEqual(len(self.http.posts), 1)

    def test_budget_paused_preview_resumes_audit_only_before_publication(self):
        with patch("xautoposter.news_preview.OpenAI.audit", side_effect=BudgetExceeded("budget")):
            first = self.run_news()
        self.assertEqual(first["preview"]["saved_next_stage"], "audit")
        self.assertEqual(self.http.mutations, 0)
        self.ai.calls.clear()
        result = self.run_news()
        self.assertEqual(result["status"], "scheduled", result)
        self.assertEqual(result["ai_billable_calls"], 1)
        self.assertEqual([kw["payload"]["text"]["format"]["name"] for _, kw in self.ai.calls if kw.get("payload")], ["audit"])
        self.assertAlmostEqual(result["preview"]["batch_cost_total_usd"], 0.0096)
        self.assertEqual(self.http.mutations, 1)

    def test_malformed_daily_limit_flag_blocks_before_any_ai(self):
        original = self.http.json

        def response(url, **kwargs):
            data, headers = original(url, **kwargs)
            if "dailyPostingLimits" in data.get("data", {}):
                data["data"]["dailyPostingLimits"][0]["isAtLimit"] = None
            return data, headers

        with patch.object(self.http, "json", side_effect=response):
            result = self.run_news()
        self.assertEqual(result["error_code"], "remote_daily_limit_inconsistent", result)
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.http.mutations, 0)

    def test_configured_optional_publisher_fallback_is_supported(self):
        self.cfg["sources"][0].pop("publisher")
        result = self.run_news()
        self.assertEqual(result["status"], "scheduled", result)
        self.assertEqual(self.http.mutations, 1)

    def test_existing_benchmark_ledger_without_preview_tables_migrates_and_keeps_costs(self):
        path = self.root / "reports/ai-cost-tests.db"
        atomic_write(path, "")
        db = Database("sqlite:///" + str(path), initialize=True)
        try:
            old_id = db.reserve_api("openai", "old-benchmark", "gpt-6.1-sol", 0.01, FIX.NOW)
            db.charge_api(old_id, 0.01, 0, 0, "charged")
        finally:
            db.close()
        result = self.run_news()
        self.assertEqual(result["status"], "scheduled", result)
        db = self.ai_db()
        try:
            self.assertEqual(db.one("SELECT effective_usd FROM api_usage WHERE id=?", (old_id,))["effective_usd"], 0.01)
            self.assertAlmostEqual(db.api_total("openai", FIX.NOW)["cost"], 0.0196)
        finally:
            db.close()

    def test_previous_checkpoint_without_new_receipt_table_resumes_audit_only(self):
        with patch("xautoposter.news_preview.OpenAI.audit", side_effect=BudgetExceeded("budget")):
            preview = run_preview(self.cfg, self.root, paid=True, source_http=self.rss,
                                  ai_http=self.ai, clock=lambda: self.clock_value)
        self.assertEqual(preview["saved_next_stage"], "audit")
        db = self.ai_db()
        try:
            db.execute("DROP TABLE preview_approvals")
        finally:
            db.close()
        self.ai.calls.clear()
        result = self.run_news()
        self.assertEqual(result["status"], "scheduled", result)
        self.assertEqual(result["ai_billable_calls"], 1)
        self.assertEqual([kw["payload"]["text"]["format"]["name"] for _, kw in self.ai.calls if kw.get("payload")], ["audit"])

    def test_missing_ledger_after_private_approval_was_cached_is_not_recreated(self):
        self.run_news(publish=False)
        path = self.root / "reports/ai-cost-tests.db"
        path.rename(self.root / "moved-private-ledger.db")
        count = len(self.ai.calls)
        result = self.run_news()
        self.assertEqual(result["error_code"], "missing_private_ledger", result)
        self.assertFalse(path.exists())
        self.assertEqual(len(self.ai.calls), count)
        self.assertEqual(self.http.mutations, 0)

    def test_cli_default_is_readonly_and_publish_flags_are_explicit(self):
        path = Path(__file__).resolve().parents[1] / 'test-news.py'
        spec = importlib.util.spec_from_file_location('news_entry', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fixture_result = {**LIVE.base_result(), 'status': 'preflight_only', 'ai_cost_or_reserved_upper_bound_usd': 0}
        with patch.object(module, 'run', return_value=fixture_result) as run, patch.object(module, 'save_report'):
            self.assertEqual(module.main([]), 0)
            self.assertFalse(run.call_args.kwargs['paid'])
            self.assertFalse(run.call_args.kwargs['publish'])
            self.assertEqual(module.main(['--paid', '--publish-one']), 0)
            self.assertTrue(run.call_args.kwargs['paid'])
            self.assertTrue(run.call_args.kwargs['publish'])


class NewsMediaRequestGuardTests(unittest.TestCase):
    def request(self):
        return {'payload': {'query': 'mutation($input: CreatePostInput!){createPost(input:$input){__typename}}',
                            'variables': {'input': {'channelId': 'fixture-channel', 'text': 'Source update',
                                                    'dueAt': iso(FIX.NOW),
                                                    'assets': [{'image': {'url': 'https://cdn.example.com/photo.png'}}]}}},
                'safe_read': False}

    def test_media_retry_permission_is_bound_to_the_exact_request_and_used_once(self):
        http = StubHTTP([{'data': {'createPost': {'__typename': 'InvalidInputError',
                                                  'message': 'Invalid image dimensions'}}},
                         {'data': {'createPost': {'__typename': 'PostActionSuccess'}}}])
        summary = LIVE.base_result()
        counted = LIVE._NewsCountedHTTP(http, summary)
        request = self.request()
        with self.assertRaises(BudgetExceeded):
            counted.assert_media_fallback_allowed()
        counted.json('https://api.buffer.com', **request)
        counted.assert_media_fallback_allowed()
        corrected = copy.deepcopy(request)
        corrected['payload']['variables']['input']['assets'] = []
        for field in ('text', 'channelId', 'dueAt'):
            changed = copy.deepcopy(corrected)
            changed['payload']['variables']['input'][field] = 'changed-value'
            with self.subTest(field=field), self.assertRaises(ValueError):
                counted.json('https://api.buffer.com', **changed)
        with self.assertRaises(ValueError):
            counted.json('https://other.example', **corrected)
        counted.json('https://api.buffer.com', **corrected)
        with self.assertRaises(BudgetExceeded):
            counted.assert_media_fallback_allowed()
        with self.assertRaises(ValueError):
            counted.json('https://api.buffer.com', **corrected)
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(summary['create_requests_this_execution'], 2)

    def test_unconfirmed_nonmedia_or_successful_response_never_grants_retry(self):
        responses = [
            {'data': {'createPost': {'__typename': 'UnexpectedError', 'message': 'Image interrupted'}}},
            {'data': {'createPost': {'__typename': 'InvalidInputError', 'message': 'Invalid dueAt'}}},
            {'data': {'createPost': {'__typename': 'PostActionSuccess'}}},
            {'data': {'createPost': None}},
            {'errors': [{'message': 'image resolver failed'}], 'data': {
                'createPost': {'__typename': 'InvalidInputError', 'message': 'Invalid image'}}},
        ]
        for response in responses:
            with self.subTest(response=response):
                http = StubHTTP([response])
                summary = LIVE.base_result()
                counted = LIVE._NewsCountedHTTP(http, summary)
                request = self.request()
                counted.json('https://api.buffer.com', **request)
                request['payload']['variables']['input']['assets'] = []
                with self.assertRaises(ValueError):
                    counted.json('https://api.buffer.com', **request)
                self.assertEqual(len(http.calls), 1)
                self.assertEqual(summary['create_requests_this_execution'], 1)


class NewsLauncherTests(CONNECT.BufferLauncherTests):
    # Reuse the fixture launcher harness, not its old Buffer-specific assertions.
    def test_commands_update_first_then_use_original_project_and_bounded_flags(self):
        result, calls, target, incoming = self.run_launcher('test-news.command')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls[0]['argv'], ['-u', incoming + '/scripts/update_local.py', '--resolve-target'])
        self.assertEqual(calls[1]['argv'], ['-u', incoming + '/scripts/update_local.py', '--target', target])
        self.assertEqual(calls[2]['argv'], ['-u', target + '/test-news.py', '--paid', '--publish-one'])
        self.assertTrue(all(c['pythonpath'] is None and c['pythonhome'] is None for c in calls))

    def test_failed_offline_update_blocks_connection_or_post_command(self):
        result, calls, _, _ = self.run_launcher('test-news.command', update_exit=2)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(calls), 2)
