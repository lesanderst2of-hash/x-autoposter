"""Offline regression: opportunities never grant approval or another paid call."""

import copy
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from test_system import NOW, StubHTTP
from xautoposter.ai import (OpenAI, InputLimitExceeded, RANK, RANK_INSTRUCTION,
                            fit_rank_candidates, request_payload, _input_bound)
from xautoposter.config import load
from xautoposter.content_strategy import (RANK_BRIEF, covered_source_keys,
                                          opportunity_signals, rank_data, source_keys)
from xautoposter.database import Database
from xautoposter.demo import FixtureAI, news_fixtures
from xautoposter.quality import draft_check, eligible_clusters, review_passes
from xautoposter.util import iso


class ContentOpportunityTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.news = news_fixtures(NOW, count=2)
        self.ai = FixtureAI()
        self.ranked = self.ai.rank(self.news, [], NOW)

    def signals(self, news=None):
        return opportunity_signals(news or self.news, NOW, 18)

    def context(self):
        return {"observed_at": iso(NOW), "metrics": {"views": 10000, "reposts": 20},
                "hotspot_topic_id": "same-event", "hotspot": {"score_components": {"interaction_growth": 8}},
                "growth": {"from_observed_at": iso(NOW-timedelta(hours=1)), "to_observed_at": iso(NOW)}}

    def test_rss_unknown_metrics_not_zero(self):
        p = self.signals()[0]["components"]
        self.assertIsNone(p["observed_views"])
        self.assertIsNone(p["verified_growth"])
        self.assertGreater(p["freshness"], 0)

    def test_observed_zero_is_known_and_does_not_imply_growth(self):
        self.news[0]["x_context"] = {"observed_at": iso(NOW), "metrics": {"views": 0}}
        p = self.signals()[0]["components"]
        self.assertEqual(p["observed_views"], 0)
        self.assertIsNone(p["observed_reposts"])
        self.assertIsNone(p["verified_growth"])

    def test_large_views_do_not_create_momentum(self):
        self.news[0]["x_context"] = self.context()
        self.news[0]["x_context"]["growth"] = None
        self.news[0]["x_context"]["metrics"]["views"] = 10**14
        p = self.signals()[0]
        self.assertEqual(p["components"]["observed_views"], 10)
        self.assertIsNone(p["components"]["verified_growth"])
        self.assertLessEqual(p["priority"], 55)

    def test_growth_requires_two_ordered_dates_matching_observation(self):
        for delta in [0, 1]:
            with self.subTest(delta=delta):
                ctx = self.context()
                ctx['growth']['from_observed_at'] = iso(NOW+timedelta(hours=delta))
                self.news[0]['x_context'] = ctx
                self.assertIsNone(self.signals()[0]['components']['verified_growth'])
        self.news[0]['x_context'] = self.context()
        self.assertEqual(self.signals()[0]['components']['verified_growth'], 8)

    def test_undated_and_future_counters_do_not_count(self):
        for value in [None, iso(NOW+timedelta(seconds=1))]:
            self.news[0]['x_context'] = {**self.context(), 'observed_at': value}
            self.assertIsNone(self.signals()[0]['components']['observed_views'])

    def test_invalid_counters_are_unknown(self):
        for value in [True, -1, '100', float('nan'), 10**16]:
            self.news[0]['x_context'] = {**self.context(), 'metrics': {'views': value}}
            self.assertIsNone(self.signals()[0]['components']['observed_views'])

    def test_input_coverage_is_local_and_inputs_unchanged(self):
        for n in self.news:
            n['x_context'] = self.context()
        before = copy.deepcopy(self.news)
        rows = self.signals()
        self.assertEqual([r['same_event_items_in_input'] for r in rows], [2, 2])
        self.assertEqual(self.news, before)

    def test_high_priority_cannot_pass_quality_or_fact_gate(self):
        self.news[0]['x_context'] = self.context()
        self.ranked[0]['value_score'] = 0
        self.assertEqual(eligible_clusters(self.ranked[:1], self.news, self.cfg, []), [])
        review = dict(quality_score=100, all_facts_supported=False, safe=True,
                      original=True, relevant=True, duplicate=False, style_issue="none")
        self.assertFalse(review_passes(review, self.cfg))

    def test_same_source_with_new_id_and_title_is_rejected_before_compose(self):
        previous = copy.deepcopy(self.news[0])
        previous['id'] = 'different-import-id'
        previous['title'] = 'different headline'
        previous['url'] += '?utm_source=older'
        recent = [{'topic_id': 'different-key', 'text': 'different words',
                   'evidence_json': json.dumps({'news': [previous]}), 'status': 'queued'}]
        reasons = []
        result = eligible_clusters(self.ranked, self.news, self.cfg, recent,
                                   on_reject=lambda code, ids: reasons.append(code))
        self.assertEqual(len(result), 1)
        self.assertIn('previously_covered_source', reasons)

    def test_same_company_different_source_events_not_blocked(self):
        recent = [{'topic_id': 'older', 'evidence_json': json.dumps({'news': [
            {**self.news[0], 'id': 'older', 'url': 'https://example.com/other-announcement'}]})}]
        self.assertEqual(len(eligible_clusters(self.ranked, self.news, self.cfg, recent)), 2)

    def test_same_source_alias_in_batch_rejected(self):
        self.news[1]['url'] = self.news[0]['url'] + '?utm_campaign=copy'
        self.assertEqual(len(eligible_clusters(self.ranked, self.news, self.cfg, [])), 1)

    def test_x_status_aliases_cannot_bypass_dedup(self):
        a = source_keys([{'url': 'https://x.com/author/status/123456789?s=20'}])
        b = source_keys([{'url': 'https://twitter.com/i/web/status/123456789'}])
        self.assertTrue(a & b)
        self.assertFalse(source_keys([{'url': 'https://x.com/author'}]))
        self.assertFalse(source_keys([{'url': 'https://example.com/'}]))

    def test_article_query_is_meaningful(self):
        a = source_keys([{'url': 'https://example.com/article?id=1'}])
        b = source_keys([{'url': 'https://example.com/article?id=2'}])
        self.assertFalse(a & b)

    def test_draft_resumption_rechecks_newly_covered_source(self):
        clusters = eligible_clusters(self.ranked, self.news, self.cfg, [])
        draft = self.ai.compose(clusters, NOW)[0]
        recent = [{'evidence_json': json.dumps({'news': clusters[0]['news']})}]
        value, reason = draft_check(draft, clusters[0], self.cfg, recent)
        self.assertIsNone(value)
        self.assertEqual(reason, 'previously_covered_source')

    def test_rejected_history_does_not_claim_public_coverage(self):
        recent = [{'status': 'rejected', 'evidence_json': json.dumps({'news': self.news})}]
        self.assertFalse(covered_source_keys(recent))

    def test_malformed_history_does_not_crash_or_change_history(self):
        recent = [{'evidence_json': '{'}, {'evidence_json': 'null'}, {'evidence_json': '[]'}]
        before = copy.deepcopy(recent)
        self.assertFalse(covered_source_keys(recent))
        self.assertEqual(recent, before)

    def test_input_fit_uses_complete_new_rank_frame(self):
        data = rank_data(self.cfg, self.news[:1], [], NOW)
        bound = _input_bound(request_payload(self.cfg, 'rank', RANK_INSTRUCTION+RANK_BRIEF, data, RANK))
        self.cfg['ai']['max_input_tokens_bound'] = bound - 1
        self.assertEqual(fit_rank_candidates(self.cfg, self.news[:1], [], 1, NOW), [])
        self.cfg['ai']['max_input_tokens_bound'] = bound
        self.assertEqual(fit_rank_candidates(self.cfg, self.news[:1], [], 1, NOW), self.news[:1])

    def test_rank_has_one_call_and_audit_does_not_receive_priority(self):
        client = OpenAI('unissued-fixture', None, None, self.cfg)
        with patch.object(client, 'call', return_value={'clusters': self.ranked}) as call:
            client.rank(self.news, [], NOW)
            self.assertEqual(call.call_count, 1)
            self.assertIn('opportunity_signals', call.call_args.args[2])
        clusters = eligible_clusters(self.ranked, self.news, self.cfg, [])
        draft = self.ai.compose(clusters, NOW)[0]
        checked, _ = draft_check(draft, clusters[0], self.cfg, [])
        with patch.object(client, 'call', return_value={'reviews': []}) as call:
            client.audit([checked], [], NOW)
            self.assertNotIn('opportunity_signals', call.call_args.args[2])
            self.assertNotIn('value_score', call.call_args.args[2]['posts'][0])

    def test_overbound_real_client_makes_zero_requests_or_reservations(self):
        db = Database('sqlite:///:memory:', initialize=True)
        self.addCleanup(db.close)
        http = StubHTTP([])
        self.cfg['ai']['max_input_tokens_bound'] = 100
        client = OpenAI('unissued-fixture', http, db, self.cfg)
        with self.assertRaises(InputLimitExceeded):
            client.rank(self.news, [], NOW)
        self.assertEqual(http.calls, [])
        self.assertEqual(db.rows('SELECT * FROM api_usage'), [])

