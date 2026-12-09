"""Hotspot-to-writing handoff; synthetic evidence and local storage only."""
import copy
import unittest
from datetime import timedelta
from unittest.mock import patch

from test_x_cli_tracking import config, record, output, Reader, NOW, BODY, LINK
import test_x_pipeline_safety as safety
from test_zero_output_recovery import topic
from xautoposter import x_cli_tracking as CLI
from xautoposter.ai import balanced_candidates, fit_rank_candidates
from xautoposter.config import load
from xautoposter.demo import news_fixtures
from xautoposter.quality import eligible_clusters


class OriginalHandoffTests(unittest.TestCase):
    def test_watched_author_survives_newer_commentary_and_author_repeats(self):
        cfg = config()
        cfg['x_tracking']['watch_accounts'] = ['thsottiaux']
        original = record('101', '201', 'thsottiaux', lang='en',
            text='A fictional wallet recovery announcement with a concrete workflow. ' + LINK)
        later = record('102', '202', 'commenter', text=BODY + ' ' + LINK,
                       created=NOW - timedelta(minutes=30))
        duplicate_author = record('103', '202', 'commenter', text=BODY + ' 新的说明。 ' + LINK,
                                 created=NOW - timedelta(minutes=10))
        third = record('104', '203', 'third', text=BODY + ' 另一条说明。 ' + LINK)
        with patch.object(CLI, 'now_utc', return_value=NOW):
            report = CLI.collect_cli_sample(cfg, Reader(output([later, duplicate_author, third]),
                                                       output([original])), NOW)
        self.assertEqual(len(report['topics']), 1)
        news, contexts = CLI.cli_report_to_news(report, cfg, NOW)
        self.assertEqual(len(news), 2)
        first = contexts[news[0]['id']]
        self.assertEqual(first['author_handle'], 'thsottiaux')
        self.assertTrue(first['watched_author'])
        self.assertEqual(first['full_text'], original['text'])
        self.assertIn(original['text'], news[0]['summary'])
        self.assertEqual(len({c['author_id'] for c in contexts.values()}), 2)
        self.assertTrue(all(c['hotspot_topic_id'] == first['hotspot_topic_id'] for c in contexts.values()))


class AllocationHandoffTests(unittest.TestCase):
    def test_each_event_gets_one_original_before_second_author(self):
        rows = news_fixtures(NOW, count=4)
        for i, row in enumerate(rows):
            row['publisher'] = str(i)
            row['x_context'] = {'hotspot_topic_id': 'event-a' if i < 2 else 'event-' + str(i)}
        ordered = balanced_candidates(rows, [])
        self.assertEqual([n['id'] for n in ordered[:3]], [rows[i]['id'] for i in (0, 2, 3)])
        self.assertEqual(ordered[3], rows[1])

    def test_matching_collected_primary_reaches_input_before_item_cap(self):
        x = news_fixtures(NOW, count=1)[0]
        articles = news_fixtures(NOW, batch=1, count=20)
        for row in articles:
            row['publisher'] = 'same-primary'
        primary = articles[-1]
        x['summary'] = 'Complete public statement. ' + primary['url'] + '?utm_source=x'
        x['x_context'] = {'hotspot_topic_id': 'event-a'}
        ordered = balanced_candidates([x], articles)
        self.assertEqual(ordered[:2], [x, primary])
        self.assertEqual(len({n['id'] for n in ordered}), 21)
        fitted = fit_rank_candidates(load(), ordered, [], 2, NOW)
        self.assertEqual(fitted, [x, primary])
        self.assertEqual(fitted[0]['summary'], x['summary'])

    def test_keyword_similarity_short_links_and_untrusted_sources_do_not_pair(self):
        x = news_fixtures(NOW, count=1)[0]
        articles = news_fixtures(NOW, batch=1, count=5)
        x['x_context'] = {'hotspot_topic_id': 'event-a'}
        for mode in ('keyword', 'short', 'low-trust', 'secondary', 'different-query'):
            rows = copy.deepcopy(articles)
            with self.subTest(mode=mode):
                x['summary'] = rows[-1]['title']
                if mode == 'short':
                    rows[-1]['url'] = 'https://t.co/example'
                    x['summary'] = rows[-1]['url']
                if mode in ('low-trust', 'secondary'):
                    x['summary'] = rows[-1]['url']
                    rows[-1]['trust'] = 0.7 if mode == 'low-trust' else 0.95
                    rows[-1]['primary_source'] = 0 if mode == 'secondary' else 1
                if mode == 'different-query':
                    rows[-1]['url'] += '?article=1'
                    x['summary'] = rows[-1]['url'].replace('article=1', 'article=2')
                self.assertEqual(balanced_candidates([x], rows)[:2], [x, rows[0]])

    def test_same_event_cannot_generate_two_clusters_but_combined_evidence_is_valid(self):
        rows = news_fixtures(NOW, count=3)
        for i, row in enumerate(rows):
            row['x_context'] = {'hotspot_topic_id': 'a' if i < 2 else 'b'}
        clusters = [{**topic([row]), 'key': 'separate-key-' + str(i)} for i, row in enumerate(rows)]
        rejected = []
        accepted = eligible_clusters(clusters, rows, load(), [], on_reject=lambda code, ids: rejected.append(code))
        self.assertEqual(len(accepted), 2)
        self.assertEqual(rejected, ['duplicate_hotspot_event'])
        accepted = eligible_clusters([topic(rows[:2])], rows, load(), [])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]['news'], rows[:2])


class PipelineHandoffTests(unittest.TestCase):
    setUp = safety.PipelineXStateTests.setUp
    track = safety.PipelineXStateTests.track

    def test_originals_and_matching_article_reach_rank_and_diagnostics(self):
        later = NOW + timedelta(hours=2)
        rows = news_fixtures(later, count=1)
        link = rows[0]['url']
        originals = [record(text=BODY + ' ' + link, observed=later),
                     record('67890', '33333', 'another', observed=later,
                            text='钱包恢复步骤里的备份提示值得单独解释。我更关心用户换设备时是否容易漏掉确认环节，这个细节比界面颜色重要。 ' + link)]
        self.track(Reader(output(originals)), later, 'resampled')
        self.collector.rss = rows
        stats = {'generated': 0}
        self.pipeline.generate(later, 'fixture-handoff', 1, stats)
        frame = self.ai.rank.call_args_list[0].args[0]
        x = [n for n in frame if n.get('x_context')]
        self.assertEqual(len(x), 2)
        self.assertEqual(len({n['x_context']['hotspot_topic_id'] for n in x}), 1)
        self.assertTrue(all(any(r['text'] in n['summary'] for r in originals) for n in x))
        self.assertEqual(frame[1]['id'], rows[0]['id'])
        self.assertEqual(stats['x_available_topics'], 1)
        self.assertEqual(stats['x_topics_in_rank'], 1)
        self.assertEqual(stats['x_originals_in_rank'], 2)
        self.assertEqual(stats['rank_input_by_source'], {'x-public-snapshot': 2, 'fixture': 1})
        self.ai.compose.assert_not_called()
        self.assertEqual(self.publisher.create_calls, 0)


if __name__ == '__main__':
    unittest.main()
