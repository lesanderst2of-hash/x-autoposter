"""Offline root/worker cleanup boundary with real Git objects and durable receipts."""
import copy
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from xautoposter.central_config import DEFAULT_CONFIG
from xautoposter.central_control import Store as Control
from xautoposter.central_maintenance import MaintenanceClient, MaintenanceError, MaintenanceManager
from xautoposter.central_postbox_runtime import (PostboxCleanupBroker, PostboxCleanupProxy,
    build_postbox_cleanup, read_buffer_post)
from xautoposter.content_media import LocalMediaStore
from xautoposter.database import Database
from xautoposter.github_postbox import (API, GitHubClient, PostboxError, Store,
    cleanup_published, encoded, reconcile_cleanup, sync)
from xautoposter.util import iso
from xautoposter.delivery_receipts import make_receipt, read_receipt
from xautoposter.github_postbox import fingerprint
from tests.test_github_postbox import GitFixture

NOW = datetime(2026, 10, 28, 8, tzinfo=UTC)
OWNER = 'owner@example.com'
TARGET = {'account_id': '1646170595720302592', 'channel_id': 'channel'}


def ident():
    return str(uuid.uuid4())


class ProxyTests(unittest.TestCase):
    def test_proxy_exposes_only_fixed_uuid_rpc_and_readonly_snapshot(self):
        class Loop:
            def __init__(self):
                self.calls = []
            def execute(self, kind, payload, now, request_id):
                self.calls.append((kind, payload, request_id))
                return {'cleanup_id': payload['cleanup_id'], 'phase': payload['phase'], 'new_commit': 'b' * 40}
        class Read:
            def snapshot(self):
                return {'commit_sha': 'a' * 40}
        task, cleanup = ident(), ident()
        loop = Loop()
        proxy = PostboxCleanupProxy(loop, Read(), {'id': task, 'lease_token': 'not-transmitted'}, lambda: NOW)
        self.assertEqual(proxy.snapshot()['commit_sha'], 'a' * 40)
        self.assertEqual(proxy.prepare_removal(['inbox/own/post.md'], 'a' * 40, cleanup), 'b' * 40)
        proxy.advance('a' * 40, 'b' * 40)
        self.assertEqual([c[0] for c in loop.calls], ['postbox_cleanup', 'postbox_cleanup'])
        self.assertTrue(all(set(c[1]) == {'cleanup_id', 'task_id', 'phase'} for c in loop.calls))
        self.assertNotIn('not-transmitted', json.dumps(loop.calls))
        self.assertNotIn('inbox/', json.dumps(loop.calls))
        with self.assertRaises(PostboxError):
            proxy.advance('c' * 40, 'b' * 40)

    def test_socket_unknown_is_preserved_and_never_retried_by_proxy(self):
        class Loop:
            calls = 0
            def execute(self, *args, **kwargs):
                self.calls += 1
                raise MaintenanceError('external_result_unknown')
        loop = Loop()
        proxy = PostboxCleanupProxy(loop, None, {'id': ident()}, lambda: NOW)
        with self.assertRaises(PostboxError) as error:
            proxy.prepare_removal(['a'], 'a' * 40, ident())
        self.assertTrue(error.exception.unknown)
        self.assertEqual(loop.calls, 1)

    def test_builder_is_closed_without_fixed_admin_files_and_does_not_connect(self):
        with patch('xautoposter.central_postbox_runtime.TOKEN_FILE', Path('/missing-postbox-token')):
            self.assertIsNone(build_postbox_cleanup({'CENTRAL_MANAGER_CONTROL_DATABASE_URL':
                'postgresql://not-used@127.0.0.1/test'}, receipts='/not-created', clock=lambda: NOW))

    def test_effective_settings_limits_only_reduce_approved_shared_buffer_caps(self):
        from xautoposter.central_postbox_runtime import _request_limits
        self.assertEqual(_request_limits({'monthly_request_budget':25,'daily_request_budget':2,'quarter_hour_request_budget':1}),[25,2,1])
        self.assertEqual(_request_limits({'monthly_request_budget':9000,'daily_request_budget':500,'quarter_hour_request_budget':500}),[2500,90,90])
        for config in ({},{'monthly_request_budget':True},{'monthly_request_budget':-1},{'monthly_request_budget':2500,'daily_request_budget':'90'}):
            with self.assertRaises(PostboxError):
                _request_limits(config)

    def test_fixed_buffer_reader_uses_only_official_read_query_and_refuses_graphql_errors(self):
        from types import SimpleNamespace
        class Reply:
            status=200
            def __init__(self,value):
                self.value=value
            def __enter__(self):
                return self
            def __exit__(self,*args):
                return None
            def read(self,_limit):
                return json.dumps(self.value).encode()
        captured=[]
        body={'data':{'post':{'id':'remote-proof','status':'sent'}}}
        def opened(request,timeout):
            captured.append((request,timeout))
            return Reply(body)
        def selected(_path,names):
            values={'BUFFER_API_KEY':'fixture-buffer-key','BUFFER_ORGANIZATION_ID':'organization',
                'BUFFER_CHANNEL_ID':TARGET['channel_id']}
            return {k:values[k] for k in names}
        with patch('xautoposter.central_postbox_runtime._selected_env',side_effect=selected), patch('urllib.request.build_opener',return_value=SimpleNamespace(open=opened)):
            self.assertEqual(read_buffer_post('remote-proof',TARGET,NOW)['id'],'remote-proof')
            request,timeout=captured[0]
            self.assertEqual(request.full_url,'https://api.buffer.com')
            self.assertEqual(request.method,'POST')
            self.assertEqual(timeout,15)
            payload=json.loads(request.data)
            self.assertTrue(payload['query'].startswith('query('))
            self.assertNotIn('mutation',payload['query'])
            self.assertEqual(payload['variables'],{'input':{'id':'remote-proof'}})
            body['errors']=[{'message':'not returned to callers'}]
            with self.assertRaises(PostboxError):
                read_buffer_post('remote-proof',TARGET,NOW)
            self.assertEqual(len(captured),2)


@unittest.skipUnless(os.name == 'posix', 'Root-private POSIX journal and Unix maintenance broker')
class BrokerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()
        self.url = str(self.folder / 'authority.sqlite')
        self.db = Database(self.url, initialize=True)
        self.addCleanup(self.db.close)
        self.control = Control(self.db)
        self.control.initialize_local()
        self.store = Store(self.db, media_store=LocalMediaStore(self.folder / 'media'), environ={})
        self.store.initialize_local()
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg['postbox'].update(enabled=True, auto_accept=True, cleanup_after_upload=True)
        self.set_config()
        for module in ('global', 'postbox'):
            self.control.set_switch(module=module, paused=False, expected_revision=1,
                operation_id=ident(), actor=OWNER, now=NOW)
        self.git = GitFixture(NOW)
        self.git.put('keep/another-post.md', b'preserve this unrelated file')
        self.post_id = self.git.post(text='发布原文。 #测试\n')
        result = sync(self.control, cfg=self.cfg, target=TARGET, clock=lambda: NOW,
            environ={}, client=self.client(), media_store=self.store.media_store)
        self.assertEqual(result['accepted'], 1)
        self.item = self.db.one('SELECT * FROM central_postbox_items WHERE post_id=?', (self.post_id,))
        self.db.execute("UPDATE posts SET status='published',buffer_id='remote-proof',published_at=? WHERE id=?",
            (iso(NOW), self.item['core_post_id']))
        post = self.db.one('SELECT * FROM posts WHERE id=?',(self.item['core_post_id'],))
        remote = {'id':'remote-proof','channelId':TARGET['channel_id'],'status':'sent','text':post['text'],
            'sentAt':iso(NOW),'externalLink':'https://x.com/'+TARGET['account_id']+'/status/123456789',
            'metadata':{'__typename':'TwitterPostMetadata','retweet':None}}
        saved = make_receipt(post,remote,channel_id=TARGET['channel_id'],account_id=TARGET['account_id'],now=NOW)
        self.assertIsNotNone(saved)
        evidence=json.loads(post['evidence_json'])
        evidence['delivery_receipt']=saved
        self.db.execute('UPDATE posts SET evidence_json=? WHERE id=?',(encoded(evidence),post['id']))
        receipt = self.control.enqueue_task(kind='sync_postbox', payload={}, operation_id=ident(),
            actor='system:planner', config_version=self.version, max_attempts=1, now=NOW)
        self.task = self.control.claim(now=NOW, kinds=['sync_postbox'], lease_seconds=300)
        self.assertEqual(self.task['id'], receipt['task_id'])
        self.now = NOW
        self.proxy_calls = []
        self.buffer_reads = []
        self.reservations = []
        self.manager_connections = []
        self.manager_queries = []
        self.active_manager_db = None
        self.broker = self.make_broker()
        self.manager = MaintenanceManager(state=self.folder, backups=self.folder / 'manager/backups',
            postbox_cleanup=self.broker, clock=lambda: self.now)
        parent = self
        class Loop:
            def execute(self, kind, payload, now, request_id):
                parent.proxy_calls.append((kind, copy.deepcopy(payload), request_id))
                value = parent.manager.handle({'id': request_id, 'kind': kind, 'payload': payload, 'at': iso(now)}, now)
                if value['status'] != 'succeeded':
                    raise MaintenanceError(value['error_code'])
                return value['result']
        self.proxy = PostboxCleanupProxy(Loop(), self.client(read_only=True), self.task, lambda: self.now)

    def set_config(self):
        before = self.control.config_state()['desired_version']
        self.control.set_config(value=self.cfg, expected_version=before, operation_id=ident(), actor=OWNER, now=NOW)
        self.version = before + 1
        self.control.apply_config(version=self.version, now=NOW)

    def client(self, read_only=False):
        def transport(method, url, headers, raw, limit):
            if read_only and method != 'GET':
                self.fail('The business read client must never perform a GitHub write')
            if getattr(self,'active_manager_db',None) is not None:
                self.assertFalse(self.active_manager_db.conn.in_transaction,'No SQL transaction may span external HTTP I/O')
            response = self.git.transport(method, url, headers, raw, limit)
            if method == 'POST' and url == API + '/git/commits':
                self.git.commits[json.loads(response[1])['sha']]['message'] = json.loads(raw)['message']
            if getattr(self, 'pause_before_cas', False) and method == 'GET' and url == API:
                self.pause_before_cas = False
                self.control.set_switch(module='postbox', paused=True, expected_revision=2,
                    operation_id=ident(), actor=OWNER, now=self.now)
            return response
        return GitHubClient('fixture-read', transport=transport)

    def manager_database(self):
        db=Database(self.url)
        self.manager_connections.append(db)
        self.active_manager_db=db
        execute,close=db.execute,db.close
        def query(statement,parameters=()):
            self.manager_queries.append(statement)
            return execute(statement,parameters)
        def finish():
            self.active_manager_db=None
            close()
        db.execute,db.close=query,finish
        return db

    def make_broker(self):
        return PostboxCleanupBroker(receipts=self.folder / 'root-cleanup',
            database_factory=self.manager_database, github_factory=self.client,
            target_loader=lambda: TARGET.copy(), clock=lambda: self.now, role_validator=lambda _db: None,
            publication_reader=self.remote_receipt, reserve_callback=self.reserve)

    def remote_receipt(self, remote_id, target, now):
        self.buffer_reads.append(remote_id)
        return {'id':remote_id,'channelId':target['channel_id'],'status':getattr(self,'remote_status','sent'),
            'text':'发布原文。 #测试\n','sentAt':iso(NOW),
            'externalLink':'https://x.com/'+target['account_id']+'/status/123456789',
            'metadata':{'__typename':'TwitterPostMetadata','retweet':None}}

    def reserve(self, now):
        from contextlib import closing
        with closing(Database(self.url)) as db:
            db.guarded_reserve('buffer','postbox_cleanup_receipt','',0,now,[(now-timedelta(days=30),2500,'calls'),(now-timedelta(days=1),90,'calls'),(now-timedelta(minutes=15),90,'calls')])
        self.reservations.append(now)

    def cleanup(self):
        return cleanup_published(self.store, self.client(read_only=True).snapshot(), self.proxy,
            target=TARGET, now=self.now)

    def intent(self):
        # Persist the same exact worker intent without making a Git mutation.
        marker = json.loads(self.item['accepted_json'])
        post = self.db.one('SELECT * FROM posts WHERE id=?', (self.item['core_post_id'],))
        paths = {self.item['source_path'] + '/' + k: v for k, v in json.loads(self.item['files_json']).items()}
        publication = {'delivery_receipt_hash':fingerprint(read_receipt(post,TARGET['account_id'],now=self.now)), 'core_post_id': self.item['core_post_id'], 'post_id': self.post_id,
            'revision': 1, 'content_hash': self.item['content_hash'], 'buffer_id': post['buffer_id'],
            'published_at': post['published_at'], 'target': marker['target']}
        key = ident()
        attempt=self.db.one('SELECT COALESCE(MAX(attempt),0)+1 AS n FROM central_postbox_cleanup WHERE post_id=?',(self.post_id,))['n']
        self.db.execute('INSERT INTO central_postbox_cleanup(id,post_id,revision,expected_commit,paths_json,'
            'publication_json,status,created_at,updated_at,attempt) VALUES(?,?,?,?,?,?,\'pending\',?,?,?)',
            (key, self.post_id, 1, self.git.head, encoded(paths), encoded(publication), iso(NOW), iso(NOW),attempt))
        return key

    def request(self, key, phase='prepare'):
        return {'id': str(uuid.uuid5(uuid.UUID(key), 'postbox-cleanup:' + phase)), 'kind': 'postbox_cleanup',
            'payload': {'cleanup_id': key, 'task_id': self.task['id'], 'phase': phase}, 'at': iso(self.now)}

    def test_actual_ops_cleanup_goes_through_root_only_two_phase_cas_and_preserves_other_files(self):
        expected = self.git.head
        result = self.cleanup()
        self.assertEqual(result[0]['state'], 'succeeded')
        self.assertNotEqual(self.git.head, expected)
        self.assertEqual(set(self.git.files), {'keep/another-post.md'})
        self.assertEqual([r[1]['phase'] for r in self.proxy_calls], ['prepare', 'advance'])
        self.assertTrue(all(set(r[1]) == {'cleanup_id', 'task_id', 'phase'} for r in self.proxy_calls))
        self.assertEqual(sum(c[0] == 'POST' and c[1] == '/graphql' for c in self.git.calls), 1)
        self.assertEqual(len(self.buffer_reads),1)
        self.assertEqual(len(self.reservations),1)
        self.assertEqual(len(self.manager_connections),2)
        self.assertLess(sum(q.startswith('SELECT') for q in self.manager_queries),90)
        self.assertEqual(self.db.one('SELECT status FROM posts')['status'], 'published')
        journal = [p for p in (self.folder / 'root-cleanup').glob('*.json') if not p.name.startswith('publication-')]
        self.assertEqual(len(journal), 2)
        self.assertTrue(all(json.loads(p.read_text())['status'] == 'succeeded' for p in journal))
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in journal))
        self.assertNotIn('fixture-read', ''.join(p.read_text() for p in journal))

    def test_prepare_does_not_move_ref_and_duplicate_phase_is_not_reexecuted(self):
        key = self.intent()
        request, before = self.request(key), self.git.head
        first = self.manager.handle(request, NOW)
        self.assertEqual(first['status'], 'succeeded')
        self.assertEqual(self.git.head, before)
        count = len([c for c in self.git.calls if c[0] == 'POST'])
        self.assertEqual(self.make_broker().handle(request, NOW), first)
        self.assertEqual(len([c for c in self.git.calls if c[0] == 'POST']), count)
        self.assertEqual(count, 2)
        self.assertEqual(len(self.buffer_reads),1)
        self.assertEqual(len(self.reservations),1)

    def test_publication_or_text_hash_or_target_drift_rejects_before_any_root_write(self):
        key = self.intent()
        for change in ['text', 'buffer', 'target', 'paths']:
            with self.subTest(change=change):
                if change == 'text':
                    self.db.execute("UPDATE posts SET text='changed' WHERE id=?", (self.item['core_post_id'],))
                elif change == 'buffer':
                    self.db.execute("UPDATE posts SET buffer_id='different' WHERE id=?", (self.item['core_post_id'],))
                elif change == 'target':
                    self.broker.target_loader = lambda: {'account_id': 'other', 'channel_id': 'channel'}
                else:
                    self.db.execute("UPDATE central_postbox_cleanup SET paths_json='{}' WHERE id=?", (key,))
                with self.assertRaises(MaintenanceError):
                    self.broker.handle(self.request(key), NOW)
                self.broker.target_loader = lambda: TARGET.copy()
                # Restore source mutations explicitly, so each independent guard is tested.
                self.db.execute('UPDATE posts SET text=?,buffer_id=? WHERE id=?',
                    ('发布原文。 #测试\n', 'remote-proof', self.item['core_post_id']))
                self.db.execute('UPDATE central_postbox_cleanup SET paths_json=? WHERE id=?',
                    (encoded({self.item['source_path']+'/'+k:v for k,v in json.loads(self.item['files_json']).items()}), key))
        self.assertFalse(any(c[0] == 'POST' for c in self.git.calls))

    def test_pause_expiry_cancel_configuration_and_proof_corruption_fail_closed(self):
        key = self.intent()
        for change in ('pause', 'expiry', 'cancel', 'config', 'hash'):
            with self.subTest(change=change):
                if change == 'pause':
                    self.db.execute("UPDATE central_switches SET desired_paused=1 WHERE module='postbox'")
                elif change == 'expiry':
                    self.now = NOW + timedelta(seconds=301)
                elif change == 'cancel':
                    self.db.execute('UPDATE central_tasks SET cancel_requested=1 WHERE id=?', (self.task['id'],))
                elif change == 'config':
                    self.db.execute('UPDATE central_config SET desired_version=applied_version+1')
                else:
                    self.db.execute("UPDATE central_operations SET request_hash=? WHERE id IN (SELECT operation_id FROM central_audit WHERE target_id=?)", ('0'*64,self.task['id']))
                with self.assertRaises(MaintenanceError):
                    self.broker.handle(self.request(key), self.now)
                self.now = NOW
                self.db.execute("UPDATE central_switches SET desired_paused=0 WHERE module='postbox'")
                self.db.execute('UPDATE central_tasks SET cancel_requested=0 WHERE id=?', (self.task['id'],))
                self.db.execute('UPDATE central_config SET desired_version=applied_version')
                from xautoposter.central_control import request_hash
                self.db.execute('UPDATE central_operations SET request_hash=? WHERE id IN (SELECT operation_id FROM central_audit WHERE target_id=?)',
                    (request_hash({'kind':'sync_postbox','payload':{},'config_version':self.version,'max_attempts':1,'actor':'system:planner'}), self.task['id']))
        self.assertFalse(any(c[0] == 'POST' for c in self.git.calls))

    def test_unknown_atomic_ref_response_is_reconciled_readonly_and_not_replayed(self):
        self.git.patch_timeout = True
        result = self.cleanup()
        self.assertEqual(result[0]['state'], 'uncertain')
        writes = sum(c[0] == 'POST' and c[1] == '/graphql' for c in self.git.calls)
        self.assertEqual(writes, 1)
        self.proxy.maintenance = None  # Reconciliation must use only the read client.
        reconcile_cleanup(self.store, self.proxy.snapshot(), now=self.now)
        result = self.cleanup()
        self.assertEqual(result, [])
        self.assertEqual(self.db.one('SELECT status FROM central_postbox_cleanup')['status'], 'succeeded')
        self.assertEqual(sum(c[0] == 'POST' and c[1] == '/graphql' for c in self.git.calls), writes)

    def test_proposed_tree_cannot_add_change_or_remove_any_unapproved_file(self):
        key = self.intent()
        original = self.git.transport
        def tamper(method, url, headers, raw, limit):
            result = original(method, url, headers, raw, limit)
            if method == 'POST' and url == API + '/git/trees':
                self.git.trees[json.loads(result[1])['sha']].pop('keep/another-post.md')
            return result
        self.git.transport = tamper
        self.assertEqual(self.broker.handle(self.request(key), NOW)['status'], 'failed')
        self.assertFalse(any(c[1] == '/graphql' for c in self.git.calls))

    def test_pause_between_prepare_and_exact_cas_prevents_new_ref_request(self):
        self.pause_before_cas = True
        result = self.cleanup()
        self.assertNotEqual(result[0]['state'], 'succeeded')
        self.assertFalse(any(c[1] == '/graphql' for c in self.git.calls))

    def test_worker_fake_published_is_rejected_by_independent_buffer_read_and_budget_is_not_replayed(self):
        self.remote_status='scheduled'
        result=self.cleanup()
        self.assertEqual(result[0]['state'],'unavailable')
        self.assertFalse(any(c[0]=='POST' for c in self.git.calls))
        self.assertEqual(len(self.buffer_reads),1)
        self.assertEqual(self.db.api_total('buffer',NOW-timedelta(days=1))['calls'],1)
        self.assertEqual(len(self.reservations),1)
        # An immutable rejected/unknown root proof does not make another query.
        key=self.db.one('SELECT id FROM central_postbox_cleanup')['id']
        with self.assertRaises(MaintenanceError):
            self.broker.handle(self.request(key),NOW)
        self.assertEqual(len(self.buffer_reads),1)

    def test_actual_not_ready_manifest_cannot_use_worker_forged_auto_approval(self):
        prefix=self.item['source_path']+'/'
        manifest=json.loads(self.git.blobs[self.git.files[prefix+'manifest.json']['sha']])
        manifest['ready']=False
        self.git.put(prefix+'manifest.json',encoded(manifest).encode())
        self.git.commit()
        files={p[len(prefix):]:v for p,v in self.git.files.items() if p.startswith(prefix)}
        text=self.item['text']
        content_hash=fingerprint({'manifest':manifest,'files':files,'text':text})
        marker=json.loads(self.item['accepted_json'])
        marker.update(content_hash=content_hash,source_commit=self.git.head)
        self.db.execute('UPDATE central_postbox_items SET source_commit=?,files_json=?,content_hash=?,accepted_json=?,manifest_json=? WHERE post_id=?',
            (self.git.head,encoded(files),content_hash,encoded(marker),encoded(manifest),self.post_id))
        evidence=json.loads(self.db.one('SELECT evidence_json FROM posts WHERE id=?',(self.item['core_post_id'],))['evidence_json'])
        evidence['github_postbox']=marker
        self.db.execute('UPDATE posts SET evidence_json=? WHERE id=?',(encoded(evidence),self.item['core_post_id']))
        self.item=self.db.one('SELECT * FROM central_postbox_items WHERE post_id=?',(self.post_id,))
        self.assertEqual(self.cleanup()[0]['state'],'unavailable')
        self.assertFalse(any(c[0]=='POST' for c in self.git.calls))
        self.assertEqual(self.buffer_reads,[])

    def test_unknown_advance_intent_without_root_journal_cannot_be_replayed(self):
        key=self.intent()
        prepared=self.broker.handle(self.request(key),NOW)
        self.db.execute("UPDATE central_postbox_cleanup SET status='uncertain',new_commit=? WHERE id=?",(prepared['result']['new_commit'],key))
        result=self.broker.handle(self.request(key,'advance'),NOW)
        self.assertEqual(result['status'],'uncertain')
        self.assertFalse(any(c[1]=='/graphql' for c in self.git.calls))

    def test_read_timeout_then_budget_shortage_can_recover_only_in_new_cleanup_attempts(self):
        from xautoposter.ai import BudgetExceeded
        original_reader,original_reserve=self.broker.publication_reader,self.broker.reserve_callback
        def timeout(remote_id,target,now):
            self.buffer_reads.append(remote_id)
            raise TimeoutError('offline transient read timeout')
        self.broker.publication_reader=timeout
        first=self.cleanup()[0]
        self.assertEqual(first['state'],'unavailable')
        self.assertEqual(len(self.buffer_reads),1)
        self.assertEqual(len(self.reservations),1)
        self.assertFalse(any(c[0]=='POST' for c in self.git.calls))
        self.broker.publication_reader=original_reader
        def exhausted(_now):
            raise BudgetExceeded()
        self.broker.reserve_callback=exhausted
        second=self.cleanup()[0]
        self.assertNotEqual(first['id'],second['id'])
        self.assertEqual(second['state'],'unavailable')
        self.assertEqual(len(self.buffer_reads),1)
        self.assertEqual(len(self.reservations),1)
        self.broker.reserve_callback=original_reserve
        third=self.cleanup()[0]
        self.assertNotEqual(second['id'],third['id'])
        self.assertEqual(third['state'],'succeeded')
        self.assertEqual(len(self.buffer_reads),2)
        self.assertEqual(len(self.reservations),2)
        self.assertEqual(sum(c[1]=='/graphql' for c in self.git.calls),1)

    def test_worker_saved_receipt_observation_change_cannot_bypass_item_buffer_cache(self):
        key=self.intent()
        self.assertEqual(self.broker.handle(self.request(key),NOW)['status'],'succeeded')
        post=self.db.one('SELECT * FROM posts WHERE id=?',(self.item['core_post_id'],))
        evidence=json.loads(post['evidence_json'])
        self.now=NOW+timedelta(seconds=10)
        evidence['delivery_receipt']['observed_at']=iso(NOW+timedelta(seconds=1))
        self.db.execute('UPDATE posts SET evidence_json=? WHERE id=?',(encoded(evidence),post['id']))
        self.db.execute("UPDATE central_postbox_cleanup SET status='unavailable' WHERE id=?",(key,))
        other=self.intent()
        self.assertEqual(self.broker.handle(self.request(other),self.now)['status'],'succeeded')
        self.assertEqual(len(self.buffer_reads),1)
        self.assertEqual(len(self.reservations),1)

    def test_rpc_extras_non_uuid_and_arbitrary_request_ids_are_rejected_before_actions(self):
        key = self.intent()
        for request in [self.request(key) | {'payload': {'cleanup_id':key,'task_id':self.task['id'],'phase':'prepare','paths':['secret']}},
                self.request(key) | {'id':ident()}, self.request(key) | {'at':None},
                self.request(key) | {'payload':{'cleanup_id':'../bad','task_id':self.task['id'],'phase':'prepare'}}]:
            with self.assertRaises(Exception):
                self.broker.handle(request, NOW)
        self.assertFalse(any(c[0] == 'POST' for c in self.git.calls))

    def test_manager_capability_default_is_closed_and_actual_callback_is_separate(self):
        value = self.manager.handle({'id':ident(),'kind':'capabilities','payload':{}},NOW)
        self.assertTrue(value['result']['postbox_cleanup']['configured'])
        old = self.manager.postbox_cleanup
        self.manager.postbox_cleanup = None
        value = self.manager.handle({'id':ident(),'kind':'capabilities','payload':{}},NOW)
        self.assertFalse(value['result']['postbox_cleanup']['configured'])
        with self.assertRaises(MaintenanceError):
            self.manager.handle(self.request(self.intent()),NOW)
        self.manager.postbox_cleanup = old
        self.assertIn('postbox_cleanup', __import__('xautoposter.central_maintenance',fromlist=['ACTIONS']).ACTIONS)
        self.assertTrue(callable(MaintenanceClient.execute))


@unittest.skipUnless(os.name == 'posix' and os.environ.get('TEST_DATABASE_URL'),
    'Needs disposable loopback PostgreSQL and real restricted LOGINs')
class NativeBrokerTests(unittest.TestCase):
    def setUp(self):
        # Reuse setup only; do not inherit or rerun the existing manager suite.
        from tests.test_central_manager_postgres import CentralManagerPostgresTests
        self.native = CentralManagerPostgresTests('test_real_operator_worker_and_independent_manager_login_complete_owner_proof')
        self.addCleanup(self.native.doCleanups)
        self.native.setUp()
        path = Path(__file__).resolve().parents[1] / 'sql/central-postbox-install.sql'
        self.native.admin.conn.execute(path.read_text(), prepare=False)
        # This reused minimal manager fixture omits central-content-install;
        # reproduce only its pre-existing Buffer budget grants, not new rights.
        self.native.admin.execute('GRANT USAGE ON SCHEMA xautoposter TO xcontrol_worker')
        self.native.admin.execute('GRANT SELECT,INSERT ON xautoposter.api_usage TO xcontrol_worker')
        self.native.admin.execute('GRANT SELECT ON xautoposter.cooldowns TO xcontrol_worker')
        self.source = BrokerTests('test_prepare_does_not_move_ref_and_duplicate_phase_is_not_reexecuted')
        self.addCleanup(self.source.doCleanups)
        self.source.setUp()
        self.key = self.source.intent()
        admin = self.native.admin
        for table in ('central_audit','central_tasks','central_config_versions','central_operations','central_config','central_switches'):
            admin.execute('DELETE FROM xcontrol.' + table)
        for table in ('central_operations','central_tasks','central_audit','central_config_versions','central_config','central_switches'):
            self.copy_table(table,'xcontrol.'+table)
        for table in ('topics','posts'):
            self.copy_table(table,'xautoposter.'+table)
        for table in ('central_postbox_items','central_postbox_cleanup'):
            self.copy_table(table,'xcontrol.'+table)

    def copy_table(self, source, destination):
        for row in self.source.db.rows('SELECT * FROM '+source):
            columns=list(row)
            self.native.admin.execute('INSERT INTO '+destination+'('+','.join(columns)+') VALUES('
                +','.join('?' for _ in columns)+')',tuple(row.values()))

    def test_real_noinherit_manager_reads_verified_cleanup_and_cannot_mutate_or_read_lease_secret(self):
        from xautoposter.central_maintenance import validate_manager_role
        from xautoposter.central_postbox_runtime import load_cleanup
        db = self.native.manager
        validate_manager_role(db)
        proof = load_cleanup(db,self.key,self.source.task['id'],TARGET,NOW)
        self.assertEqual(proof['content']['text'],'发布原文。 #测试\n')
        self.assertEqual(proof['publication']['buffer_id'],'remote-proof')
        for query in ("UPDATE xcontrol.central_postbox_cleanup SET status='succeeded'",
                      "UPDATE xautoposter.posts SET status='published'",
                      'SELECT lease_token FROM xcontrol.central_tasks'):
            self.native.denied(db,query)
        self.native.denied(self.native.worker,'SET ROLE xcontrol_manager')
        self.native.admin.execute("UPDATE xautoposter.posts SET text='forged' WHERE id=?",(self.source.item['core_post_id'],))
        with self.assertRaises(PostboxError):
            load_cleanup(db,self.key,self.source.task['id'],TARGET,NOW)

    def test_root_buffer_read_and_business_reservation_share_actual_postgres_lock_and_90_call_cap(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing
        import threading
        from xautoposter.central_runtime import validate_worker_role
        from xautoposter.central_postbox_runtime import reserve_buffer_read
        from xautoposter.ai import BudgetExceeded
        _, _, worker_url = self.native.restricted('xcontrol_worker')
        for _ in range(89):
            self.native.admin.reserve_api('buffer','fixture','',0,NOW)
        barrier = threading.Barrier(2)
        def ordinary():
            with closing(Database(worker_url)) as db:
                validate_worker_role(db)
                barrier.wait()
                try:
                    db.guarded_reserve('buffer','query','',0,NOW,[(NOW-timedelta(days=30),2500,'calls'),
                        (NOW-timedelta(days=1),90,'calls'),(NOW-timedelta(minutes=15),90,'calls')])
                    return 'reserved'
                except BudgetExceeded:
                    return 'denied'
        def root_read():
            barrier.wait()
            try:
                reserve_buffer_read(NOW)
                return 'reserved'
            except BudgetExceeded:
                return 'denied'
        with patch('xautoposter.central_postbox_runtime._selected_env',return_value={'CENTRAL_WORKER_DATABASE_URL':worker_url}), patch('xautoposter.central_postbox_runtime.buffer_limits',return_value=[2500,90,90]):
            with ThreadPoolExecutor(max_workers=2) as executor:
                a,b=executor.submit(ordinary),executor.submit(root_read)
                self.assertEqual(sorted([a.result(),b.result()]),['denied','reserved'])
        self.assertEqual(self.native.admin.api_total('buffer',NOW-timedelta(days=1))['calls'],90)
        self.native.denied(self.native.manager,"INSERT INTO xautoposter.api_usage(id,provider,stage,model,created_at,effective_usd,result) VALUES('forged','buffer','query','',?,0,'reserved')",(iso(NOW),))


if __name__ == '__main__':
    unittest.main()
