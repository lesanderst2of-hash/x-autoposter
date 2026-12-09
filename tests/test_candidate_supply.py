"""Input allocation and primary-source dates; all traffic is synthetic."""
import copy
import unittest
from datetime import timedelta
from unittest.mock import patch

from test_system import Base, NOW
from test_zero_output_recovery import topic
from xautoposter.ai import balanced_candidates
from xautoposter.collectors import Collector
from xautoposter.config import load, validate
from xautoposter.demo import news_fixtures
from xautoposter.news_preview import usable_news
from xautoposter.util import iso


class CandidateSupplyTests(unittest.TestCase):
    def test_popular_pool_cannot_displace_all_news_or_a_second_publisher(self):
        x = news_fixtures(NOW, count=25)
        rss = news_fixtures(NOW, batch=1, count=25)
        for i, row in enumerate(x):
            row['publisher'] = 'author-' + str(i)
        for i, row in enumerate(rss):
            row['publisher'] = 'Media A' if i < 20 else 'Media B'
        chosen = balanced_candidates(x, rss)[:25]
        self.assertEqual(sum(n in x for n in chosen), 13)
        self.assertEqual(sum(n in rss for n in chosen), 12)
        self.assertEqual({n['publisher'] for n in chosen if n in rss}, {'Media A', 'Media B'})
        self.assertEqual(len({n['id'] for n in chosen}), 25)
        cfg = load()
        actual = usable_news(x + rss, cfg, NOW, priority_ids={n['id'] for n in x})
        self.assertEqual(sum(n in rss for n in actual), 12)

    def test_spare_capacity_is_reused_and_ids_are_unique(self):
        rows = news_fixtures(NOW, count=5)
        self.assertEqual(balanced_candidates(rows[:1], rows), rows)
        self.assertEqual(balanced_candidates([], []), [])

    def test_declared_utc_field_preserves_real_publication_time_and_context(self):
        cfg = load()
        source = copy.deepcopy(next(s for s in cfg['sources'] if s['id'] == 'ledger-official'))
        source['enabled'] = True
        cfg['sources'] = [source]
        body = 'Fictional original context. ' * 160
        data = {'title': {'rendered': 'Fictional hardware announcement'},
                'link': 'https://www.ledger.com/fictional-test-only',
                'content': {'rendered': body},
                'date_gmt': (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat()}
        class HTTP:
            def json(self, *a, **k): return [data], {}
        collector = Collector(HTTP(), cfg)
        item = collector.json_api(source)[0]
        row = collector.convert(source, item, NOW)
        self.assertEqual(row.published_at, iso(NOW - timedelta(hours=1)))
        self.assertGreater(len(row.summary), cfg['collection']['max_source_chars'])
        source.pop('published_timezone')
        raw = collector.json_api(source)[0]
        self.assertIsNone(collector.convert(source, raw, NOW))
        source['published_timezone'] = 'local'
        with patch('xautoposter.config.public_url'), self.assertRaises(ValueError):
            validate(cfg)


class IncompleteEvidenceTests(Base):
    def test_missing_evidence_is_retained_without_draft_or_publication(self):
        rows = news_fixtures(NOW, count=1)
        self.collector.collect = lambda now: rows
        self.ai.rank = lambda *args: [{**topic(rows), 'reliable': False,
                                      'assessment_reason': 'Original announcement missing.'}]
        result = self.pipeline.run(NOW)
        self.assertEqual(result['generated'], 0)
        self.assertEqual(result['submitted'], 0)
        self.assertEqual(result['ranking_rejection_reasons'], {'evidence_incomplete': 1})
        self.assertEqual(result['corroboration_pending'], 1)
        self.assertEqual(result['rank_best_value_score'], 90)
        self.assertIsNone(self.db.one('SELECT evaluated_at FROM news')['evaluated_at'])


if __name__ == '__main__':
    unittest.main()
