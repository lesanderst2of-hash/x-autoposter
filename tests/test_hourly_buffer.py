import copy
import unittest
from datetime import datetime, timezone

from xautoposter.buffer import Buffer
from xautoposter.config import load
from xautoposter.transport import RemoteError


class BatchSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        self.cfg = load('config/settings.json')
        self.cfg['buffer']['batch_snapshot_reads'] = True
        self.client = Buffer('unused', 'org', 'channel', None, None, self.cfg)
        self.channel = {'id': 'channel', 'organizationId': 'org', 'service': 'twitter',
                        'timezone': 'Asia/Shanghai', 'isQueuePaused': False,
                        'isDisconnected': False, 'isLocked': False,
                        'metadata': {'__typename': 'TwitterMetadata', 'subscriptionType': 'premium'}}
        self.calls = []

    def page(self, ids=(), more=False, cursor=None):
        return {'edges': [{'node': {'id': i}} for i in ids],
                'pageInfo': {'hasNextPage': more, 'endCursor': cursor}}

    def responses(self, *values):
        pending = iter(values)
        def query(q, variables, now, **kwargs):
            self.calls.append((q, variables))
            return copy.deepcopy(next(pending))
        self.client.query = query

    def test_single_request_preserves_channel_and_deduplicates(self):
        self.responses({'channel': self.channel, 'queue': self.page(['one']),
                        'recent': self.page(['one', 'two'])})
        result = self.client.snapshot(self.now, self.now)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([p['id'] for p in result['posts']], ['one', 'two'])
        self.assertEqual([p['id'] for p in result['queue']], ['one'])
        self.assertTrue(self.client._x_subscription_verified)
        self.assertNotIn('mutation', self.calls[0][0])

    def test_next_page_is_fetched_without_repeating_first_page(self):
        self.responses({'channel': self.channel, 'queue': self.page(['one'], True, 'next'),
                        'recent': self.page()}, {'posts': self.page(['two'])})
        result = self.client.snapshot(self.now, self.now)
        self.assertEqual([p['id'] for p in result['queue']], ['one', 'two'])
        self.assertEqual(self.calls[1][1]['after'], 'next')

    def test_wrong_channel_stops(self):
        self.responses({'channel': dict(self.channel, id='wrong'),
                        'queue': self.page(), 'recent': self.page()})
        with self.assertRaises(RemoteError):
            self.client.snapshot(self.now, self.now)

    def test_truncated_queue_is_never_accepted(self):
        self.cfg['buffer']['max_pages'] = 1
        self.responses({'channel': self.channel, 'queue': self.page(['one'], True, 'next'),
                        'recent': self.page()})
        with self.assertRaises(RemoteError):
            self.client.snapshot(self.now, self.now)
