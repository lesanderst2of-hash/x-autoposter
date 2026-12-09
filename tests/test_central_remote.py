"""Single-operation remote receipts; every supplier call is an offline fake."""

import copy
import hashlib
import json
from datetime import timedelta
from pathlib import Path
import uuid

from test_system import Base, NOW
from xautoposter.buffer import AmbiguousDelivery, DefinitiveRejection
from xautoposter.central_config import DEFAULT_CONFIG
from xautoposter.central_content import central_policy_hash, Store as ContentStore, approval_reason
from xautoposter.central_control import Store as ControlStore, request_hash
from xautoposter.central_remote import (DELETE, EDIT, READ, RemoteManager, RemoteOperationError,
                                       remote_fingerprint)
from xautoposter.transport import RemoteError
from xautoposter.util import iso


OWNER = 'owner@example.com'
REMOTE = {'id': 'remote-1', 'channelId': 'channel-1', 'text': 'Approved text stays unchanged.',
          'status': 'scheduled', 'dueAt': iso(NOW + timedelta(hours=1)),
          'updatedAt': iso(NOW - timedelta(minutes=5)), 'createdAt': iso(NOW - timedelta(hours=2)),
          'sentAt': None, 'externalLink': None, 'schedulingType': 'automatic', 'shareMode': 'customScheduled',
          'allowedActions': ['updatePostSchedule', 'updatePost', 'deletePost'], 'assets': [],
          'metadata': {'__typename': 'TwitterPostMetadata', 'type': 'post', 'isAiGenerated': True,
                       'retweet': None, 'threadCount': 0, 'thread': []}}
CHANNEL = {'id': 'channel-1', 'serviceId': '123', 'service': 'twitter', 'organizationId': 'organization-1',
           'isDisconnected': False, 'isLocked': False, 'isQueuePaused': False}


class API:
    def __init__(self):
        self.channel, self.organization = 'channel-1', 'organization-1'
        self._x_account_id = '123'
        self.remote, self.calls = copy.deepcopy(REMOTE), []
        self.central_submission_context = None
        self.failure, self.typed, self.after_mutation = None, None, None
        self.readback_wrong, self.direct_error, self.snapshot_error = False, False, False

    def query(self, query, variables, now, *, mutation=False):
        self.calls.append(('mutation' if mutation else 'read', query, copy.deepcopy(variables)))
        if not mutation:
            return {'post': copy.deepcopy(self.remote)}
        if self.failure:
            if self.failure == 'graphql':
                return {'errors': [{'message': 'private provider text'}]}
            raise self.failure
        field = 'editPost' if query == EDIT else 'deletePost'
        if self.typed:
            return {field: {'__typename': self.typed, 'message': 'private provider text'}}
        if field == 'editPost':
            self.remote['dueAt'] = variables['input']['dueAt']
            self.remote['shareMode'] = variables['input']['mode']
            self.remote['updatedAt'] = iso(now)
            acknowledged = copy.deepcopy(self.remote)
            if self.readback_wrong:
                self.remote['text'] = 'Changed by a concurrent remote editor.'
            result = {field: {'__typename': 'PostActionSuccess', 'post': acknowledged}}
        else:
            result = {field: {'__typename': 'DeletePostSuccess', 'id': self.remote['id']}}
            if not self.readback_wrong:
                self.remote = None
        if self.after_mutation:
            self.after_mutation()
        return result

    def get_post(self, remote_id, now):
        self.calls.append(('get_post', remote_id))
        if self.direct_error:
            raise RemoteError('Buffer GraphQL query failed')
        return copy.deepcopy(self.remote)

    def snapshot(self, now, since):
        self.calls.append(('snapshot', now))
        if self.snapshot_error:
            raise RemoteError('pagination incomplete')
        posts = [copy.deepcopy(self.remote)] if self.remote else []
        queue = [post for post in posts if post['status'] in ('scheduled', 'sending')]
        return {'channel': copy.deepcopy(CHANNEL), 'posts': posts, 'queue': queue}


class RemoteManagementTests(Base):
    def setUp(self):
        super().setUp()
        # Supplier/state contracts retain the actual database file and transaction
        # semantics. The explicit durable-started crash case keeps FULL/DELETE.
        if self._testMethodName != 'test_crash_after_durable_started_marker_never_replays_mutation':
            self.db.execute('PRAGMA synchronous=OFF')
            self.db.execute('PRAGMA journal_mode=MEMORY')
        self.control = ControlStore(self.db)
        # A disposable fixture includes the two new command kinds before the
        # shared schema integration lands. All other schema checks remain active.
        schema = Path(__file__).resolve().parents[1] / 'xautoposter/central_control_schema.sql'
        text = schema.read_text()
        if "'edit_remote'" not in text:
            text = text.replace("'cancel_local'", "'cancel_local','edit_remote','cancel_remote'")
        self.db.conn.executescript(text)
        self.api = API()
        self.pipeline.publisher = self.api
        self.seed(1)
        self.local = self.db.posts(['ready'])[0]
        self.api.remote['text'] = self.local['text']
        self.db.update_post(self.local['id'], NOW, status='queued', buffer_id='remote-1',
                            due_at=REMOTE['dueAt'])
        self.db.execute('UPDATE posts SET expires_at=? WHERE id=?',
                        (iso(NOW + timedelta(days=2)), self.local['id']))
        self.clock = lambda: NOW

    def payload(self, kind='edit_remote'):
        value = {'post_id': self.local['id'], 'remote_id': 'remote-1',
                 'expected_remote_fingerprint': remote_fingerprint(self.api.remote),
                 'account_id': '123', 'channel_id': 'channel-1'}
        if kind == 'edit_remote':
            value['patch'] = {'due_at': iso(NOW + timedelta(hours=2))}
        return value

    def manager(self, kind='edit_remote', payload=None):
        payload = self.payload(kind) if payload is None else payload
        created_at = self.clock()
        task_id, operation_id, token = (str(uuid.uuid4()) for _ in range(3))
        task = {'id': task_id, 'kind': kind, 'actor': OWNER, 'lease_token': token,
                'payload': payload, 'config_version': 1, 'max_attempts': 1}
        hash_ = request_hash({'kind': kind, 'payload': payload, 'actor': OWNER,
                              'config_version': 1, 'max_attempts': 1})
        with self.db.transaction():
            self.db.execute('INSERT INTO central_tasks(id,kind,status,revision,attempt,created_at,updated_at,'
                'lease_token,lease_expires_at,payload_json,actor,config_version,max_attempts,available_at) '
                "VALUES(?,?,'running',2,1,?,?,?,?,?,?,1,1,?)",
                (task_id, kind, iso(created_at), iso(created_at), token, iso(created_at+timedelta(minutes=5)),
                 json.dumps(payload), OWNER, iso(created_at)))
            self.db.execute('INSERT INTO central_operations(id,kind,request_hash,response_json,created_at) '
                "VALUES(?,'enqueue_task',?,?,?)", (operation_id, hash_, json.dumps({'task_id':task_id}), iso(created_at)))
            self.db.execute('INSERT INTO central_audit(operation_id,actor,kind,target_id,created_at) VALUES(?,?,?,?,?)',
                            (operation_id,OWNER,kind,task_id,iso(created_at)))
        return RemoteManager(self.pipeline, task, clock=lambda: self.clock()), payload

    def pause(self, *, publication=None, global_pause=None):
        if publication is not None:
            self.db.execute('UPDATE central_control SET desired_paused=1,updated_at=? WHERE id=1',
                            (iso(publication),))
        if global_pause is not None:
            self.db.execute("UPDATE central_switches SET desired_paused=1,updated_at=? WHERE module='global'",
                            (iso(global_pause),))

    def approved_central_post(self):
        """Build a real offline evidence/audit/human-approval ledger, not a stub."""
        self.control.set_config(value=DEFAULT_CONFIG, expected_version=1, operation_id=str(uuid.uuid4()), now=NOW)
        self.control.apply_config(version=2, now=NOW)
        content=ContentStore(self.db)
        content.initialize_local()
        source={'platform':'zhihu','external_id':'123','url':'https://www.zhihu.com/question/123',
                'title':'离线测试资料','body':'资料说明这是用于验证中央审核与远端改期绑定的离线测试。',
                'published_at':iso(NOW-timedelta(hours=1)),'author':'fixture','metrics':{}}
        content.put_sources([source],NOW)
        content.put_topic('remote-test-event','离线审核主题',{'source_ids':['zhihu:123']},NOW)
        frozen=content.freeze_evidence('remote-test-event',1,['zhihu:123'],NOW)
        draft=content.save_draft(evidence_id=frozen['id'],body='这份资料讨论了审核与排期的联系。',
                hashtags=['#测试'],claims=[{'statement':'验证审核与改期绑定','source_id':'zhihu:123',
                'quote':'用于验证中央审核与远端改期绑定'}],config_hash='a'*64,now=NOW)
        content.audit(draft['id'],draft['revision'],{'passed':True,'provider':'offline-independent'},
                      central_policy_hash(self.pipeline, self.control.config_state()['applied']),NOW)
        requested=self.control.enqueue_task(kind='approve_draft',payload={'draft_id':draft['id'],
                'expected_revision':draft['revision'],'account_id':'123','channel_id':'channel-1'},
                actor=OWNER,operation_id=str(uuid.uuid4()),now=NOW)
        command=self.control.claim(now=NOW,kinds=['approve_draft'])
        self.assertEqual(requested['task_id'],command['id'])
        result=content.approve(draft['id'],draft['revision'],owner=OWNER,command_task_id=command['id'],
                lease_token=command['lease_token'],policy_hash=central_policy_hash(self.pipeline, self.control.config_state()['applied']),
                target={'account_id':'123','channel_id':'channel-1'},now=NOW)
        self.control.finish_result(task_id=command['id'],lease_token=command['lease_token'],now=NOW,result=result)
        self.db.execute('UPDATE posts SET buffer_id=NULL WHERE id=?',(self.local['id'],))
        self.db.update_post(result['post_id'],NOW,status='queued',buffer_id='remote-1',due_at=REMOTE['dueAt'])
        self.local=self.db.one('SELECT * FROM posts WHERE id=?',(result['post_id'],))
        self.api.remote['text']=self.local['text']
        self.assertIsNone(approval_reason(self.pipeline,self.local,NOW))
        return content,draft,source,command

    def assert_code(self, code, call, *, uncertain=None):
        with self.assertRaises(RemoteOperationError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        if uncertain is not None:
            self.assertEqual(caught.exception.uncertain, uncertain)
        self.assertNotIn('private provider text', str(caught.exception))
        return caught.exception

    def test_inspect_is_readonly_compact_and_does_not_expose_full_text_or_source_urls(self):
        manager, _ = self.manager()
        self.api.remote['text'] = '长' * 20000
        result = manager.inspect('remote-1')
        self.assertEqual(result['fingerprint'],remote_fingerprint(self.api.remote))
        self.assertLess(len(json.dumps(result)),8192)
        self.assertNotIn('text',result['remote'])
        self.assertEqual([call[0] for call in self.api.calls],['read'])

    def test_edit_only_changes_due_at_and_preserves_original_content_review(self):
        manager,payload = self.manager()
        before = self.db.one('SELECT * FROM posts WHERE id=?',(self.local['id'],))
        result = manager.execute('edit_remote',payload)
        self.assertEqual(result['status'],'confirmed')
        self.assertEqual(result['after']['status'],'scheduled')
        self.assertEqual(result['remote_compare'],'optimistic_preflight_no_remote_cas')
        after = self.db.one('SELECT * FROM posts WHERE id=?',(self.local['id'],))
        for key in ('text','text_hash','evidence_json','review_mode','buffer_id'):
            self.assertEqual(before[key],after[key])
        self.assertEqual(after['due_at'],payload['patch']['due_at'])
        mutations = [call for call in self.api.calls if call[0]=='mutation']
        self.assertEqual(len(mutations),1)
        self.assertEqual(mutations[0][1],EDIT)
        self.assertEqual(mutations[0][2],{'input':{'id':'remote-1','dueAt':payload['patch']['due_at'],'mode':'customScheduled'}})
        self.assertEqual(self.api.central_submission_context,None)
        messages = ' '.join(row['message'] for row in self.db.rows('SELECT message FROM events WHERE event_type LIKE ?',('central_remote_%',)))
        self.assertNotIn(REMOTE['text'],messages)

    def test_edit_remote_content_must_match_local_approved_wire_even_after_owner_inspection(self):
        self.api.remote['text']='Owner inspected this remote drift, but the content has not been reapproved.'
        manager,payload=self.manager()
        self.assert_code('remote_publication_conflict',lambda:manager.execute('edit_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_native_quote_schedule_preserves_exact_pinned_local_comment_and_quote_identity(self):
        comment=self.local['text']
        quote_url='https://x.com/fixture/status/123456'
        complete=comment+'\n'+quote_url
        evidence={'claims':[{'source_id':'x:123456'}],
                  'news':[{'id':'x:123456','url':quote_url}],
                  'publication':{'version':1,'text':comment,'quote_id':'123456','quote_url':quote_url}}
        self.db.execute('UPDATE posts SET text=?,text_hash=?,evidence_json=? WHERE id=?',
                        (complete,hashlib.sha256(complete.encode()).hexdigest(),json.dumps(evidence),self.local['id']))
        self.api.remote['metadata']['retweet']={'id':'123456','url':quote_url}
        manager,payload=self.manager()
        result=manager.execute('edit_remote',payload)
        self.assertEqual(result['status'],'confirmed')
        self.assertEqual(self.api.remote['text'],comment)
        self.assertEqual(self.api.remote['metadata']['retweet']['id'],'123456')

    def test_unapproved_native_quote_or_thread_cannot_be_kept_by_a_schedule_edit(self):
        self.api.remote['metadata']['retweet']={'id':'123456','url':'https://x.com/a/status/123456'}
        manager,payload=self.manager()
        self.assert_code('remote_publication_conflict',lambda:manager.execute('edit_remote',payload))
        self.api.remote['metadata']['retweet']=None
        self.api.remote['metadata'].update(threadCount=1,thread=[{'text':'Unreviewed reply','assets':[]}])
        manager,payload=self.manager()
        self.assert_code('capability_unavailable',lambda:manager.execute('edit_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_attached_media_schedule_edit_is_unavailable_until_asset_identity_can_be_proven(self):
        for local_media,remote_media in ((True,False),(False,True)):
            with self.subTest(local_media=local_media,remote_media=remote_media):
                evidence={'media':[{'sha256':'a'*64,'pixel_sha256':'b'*64}]} if local_media else {}
                self.db.execute('UPDATE posts SET evidence_json=? WHERE id=?',(json.dumps(evidence),self.local['id']))
                self.api.remote['assets']=([{'id':'asset-1','mimeType':'image/png','type':'image',
                                              'source':'https://cdn.example.com/asset.png'}] if remote_media else [])
                manager,payload=self.manager()
                self.assert_code('capability_unavailable',lambda:manager.execute('edit_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_current_central_owner_approval_and_source_evidence_allow_pure_text_schedule_edit(self):
        self.approved_central_post()
        manager,payload=self.manager()
        self.assertEqual(manager.execute('edit_remote',payload)['status'],'confirmed')

    def test_changed_central_source_blocks_schedule_edit_even_if_remote_text_is_identical(self):
        content,_,source,_=self.approved_central_post()
        content.put_sources([{**source,'body':source['body']+'来源随后修改。'}],NOW+timedelta(seconds=1))
        manager,payload=self.manager()
        self.assert_code('central_approval_unavailable',lambda:manager.execute('edit_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_revoked_central_owner_approval_blocks_schedule_edit_but_not_confirmed_withdrawal(self):
        _,_,_,command=self.approved_central_post()
        self.db.execute('UPDATE central_tasks SET cancel_requested=1 WHERE id=?',(command['id'],))
        manager,payload=self.manager()
        self.assert_code('central_approval_unavailable',lambda:manager.execute('edit_remote',payload))
        self.api.remote['text']='Drifted remote content must still be retractable.'
        self.api.remote['assets']=[{'id':'asset-1','mimeType':'image/png','type':'image',
                                  'source':'https://cdn.example.com/asset.png'}]
        manager,payload=self.manager('cancel_remote')
        self.assertEqual(manager.execute('cancel_remote',payload)['status'],'confirmed')

    def test_source_invalidated_during_remote_preflight_is_rechecked_before_mutation(self):
        content,_,source,_=self.approved_central_post()
        manager,payload=self.manager()
        original_guard=manager._edit_content_guard
        calls=[]

        def invalidate_after_first_check(local,remote):
            original_guard(local,remote)
            calls.append(True)
            if len(calls)==1:
                content.put_sources([{**source,'body':source['body']+'来源在读回期间修改。'}],NOW)

        manager._edit_content_guard=invalidate_after_first_check
        self.assert_code('central_approval_unavailable',lambda:manager.execute('edit_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_confirmed_task_replay_returns_receipt_without_another_supplier_call(self):
        manager,payload = self.manager()
        first = manager.execute('edit_remote',payload)
        count = len(self.api.calls)
        self.assertEqual(manager.execute('edit_remote',payload),first)
        self.assertEqual(len(self.api.calls),count)

    def test_cancel_needs_delete_ack_and_independent_complete_queue_readback(self):
        manager,payload = self.manager('cancel_remote')
        result = manager.execute('cancel_remote',payload)
        self.assertTrue(result['delete_acknowledged'])
        self.assertTrue(result['complete_queue_verified_absent'])
        self.assertFalse(result['platform_post_deleted'])
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?',(self.local['id'],))['status'],'cancelled')
        self.assertEqual([c[0] for c in self.api.calls],['snapshot','read','mutation','get_post','snapshot'])
        self.assertEqual([c[1] for c in self.api.calls if c[0]=='mutation'],[DELETE])

    def test_cancel_queued_before_either_current_stop_requires_new_owner_confirmation(self):
        for publication, global_pause in ((NOW+timedelta(seconds=1), NOW-timedelta(seconds=1)),
                                           (NOW-timedelta(seconds=1), NOW+timedelta(seconds=1)),
                                           (NOW+timedelta(seconds=1), NOW+timedelta(seconds=2))):
            with self.subTest(publication=publication, global_pause=global_pause):
                self.clock=lambda:NOW
                manager,payload=self.manager('cancel_remote')
                self.pause(publication=publication,global_pause=global_pause)
                self.clock=lambda:NOW+timedelta(seconds=3)
                self.assert_code('owner_reconfirmation_required',lambda:manager.execute('cancel_remote',payload))
        self.assertEqual(self.api.calls,[])
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?',(self.local['id'],))['status'],'queued')

    def test_new_owner_cancel_after_both_stops_can_retract_one_confirmed_schedule(self):
        self.pause(publication=NOW+timedelta(seconds=1),global_pause=NOW+timedelta(seconds=2))
        self.clock=lambda:NOW+timedelta(seconds=3)
        manager,payload=self.manager('cancel_remote')
        result=manager.execute('cancel_remote',payload)
        self.assertEqual(result['remote_status'],'deleted_from_buffer')
        self.assertTrue(result['complete_queue_verified_absent'])
        self.assertFalse(result['platform_post_deleted'])
        self.assertEqual(len([c for c in self.api.calls if c[0]=='mutation']),1)
        self.assertTrue(self.db.one('SELECT desired_paused FROM central_control WHERE id=1')['desired_paused'])
        self.assertTrue(self.db.one("SELECT desired_paused FROM central_switches WHERE module='global'")['desired_paused'])

    def test_cancel_confirmation_at_exact_stop_timestamp_is_new_enough(self):
        self.pause(publication=NOW,global_pause=NOW)
        manager,payload=self.manager('cancel_remote')
        self.assertEqual(manager.execute('cancel_remote',payload)['status'],'confirmed')

    def test_control_state_missing_or_malformed_closes_withdrawal_exception(self):
        manager,payload=self.manager('cancel_remote')
        for table,where in (('central_control','id=1'),('central_switches',"module='global'")):
            with self.subTest(table=table):
                self.db.execute(f'UPDATE {table} SET updated_at=? WHERE {where}',('invalid-time',))
                self.assert_code('central_control_unavailable',lambda:manager.execute('cancel_remote',payload))
                self.db.execute(f'UPDATE {table} SET updated_at=? WHERE {where}',(iso(NOW),))
        self.db.execute("DELETE FROM central_switches WHERE module='global'")
        self.assert_code('central_control_unavailable',lambda:manager.execute('cancel_remote',payload))
        self.assertEqual(self.api.calls,[])

    def test_withdrawal_exception_still_requires_owner_proof_live_lease_and_database(self):
        self.pause(publication=NOW,global_pause=NOW)
        manager,payload=self.manager('cancel_remote')
        self.db.execute('DELETE FROM central_audit WHERE target_id=?',(manager.task['id'],))
        self.assert_code('owner_command_required',lambda:manager.execute('cancel_remote',payload))
        manager,payload=self.manager('cancel_remote')
        self.db.execute('UPDATE central_tasks SET cancel_requested=1 WHERE id=?',(manager.task['id'],))
        self.assert_code('lease_lost',lambda:manager.execute('cancel_remote',payload))
        manager,payload=self.manager('cancel_remote')
        self.clock=lambda:NOW+timedelta(minutes=6)
        self.assert_code('lease_lost',lambda:manager.execute('cancel_remote',payload))
        self.assertEqual(self.api.calls,[])

    def test_later_pause_does_not_block_readonly_confirmed_cancel_receipt(self):
        manager,payload=self.manager('cancel_remote')
        first=manager.execute('cancel_remote',payload)
        calls=len(self.api.calls)
        self.pause(publication=NOW+timedelta(seconds=1),global_pause=NOW+timedelta(seconds=2))
        self.clock=lambda:NOW+timedelta(minutes=6)
        self.assertEqual(manager.execute('cancel_remote',payload),first)
        self.assertEqual(len(self.api.calls),calls)

    def test_new_pause_during_preflight_blocks_delete_before_any_mutation(self):
        manager,payload=self.manager('cancel_remote')
        original_read=manager._read

        def read_then_pause(remote_id):
            post=original_read(remote_id)
            self.pause(publication=NOW+timedelta(seconds=1))
            self.clock=lambda:NOW+timedelta(seconds=2)
            return post

        manager._read=read_then_pause
        self.assert_code('owner_reconfirmation_required',lambda:manager.execute('cancel_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_pause_after_delete_is_not_claimed_to_recall_inflight_request(self):
        manager,payload=self.manager('cancel_remote')
        self.api.after_mutation=lambda:self.pause(global_pause=NOW+timedelta(seconds=1))
        self.assert_code('external_result_unknown',lambda:manager.execute('cancel_remote',payload),uncertain=True)
        self.assertIsNone(self.api.remote)
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?',(self.local['id'],))['status'],'uncertain')

    def test_generic_post_read_error_is_not_mislabeled_as_proven_not_found(self):
        manager,payload = self.manager('cancel_remote')
        self.api.direct_error=True
        result=manager.execute('cancel_remote',payload)
        self.assertEqual(result['direct_readback'],'unavailable')
        self.assertTrue(result['delete_acknowledged'])
        self.assertTrue(result['complete_queue_verified_absent'])

    def test_status_drift_permission_failure_or_near_due_prevents_every_mutation(self):
        scenarios=[('sent','remote_post_not_scheduled'),('sending','remote_post_not_scheduled'),
                   ('error','remote_post_not_scheduled')]
        for status,code in scenarios:
            self.api.remote=copy.deepcopy(REMOTE)
            self.api.remote['status']=status
            manager,payload=self.manager()
            self.assert_code(code,lambda:manager.execute('edit_remote',payload))
        self.api.remote=copy.deepcopy(REMOTE)
        self.api.remote['allowedActions']=[]
        manager,payload=self.manager()
        self.assert_code('remote_permission_unavailable',lambda:manager.execute('edit_remote',payload))
        self.api.remote=copy.deepcopy(REMOTE)
        self.api.remote['dueAt']=iso(NOW+timedelta(seconds=30))
        manager,payload=self.manager()
        self.assert_code('remote_post_not_scheduled',lambda:manager.execute('edit_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_remote_fingerprint_drift_and_wrong_target_fail_without_writes(self):
        manager,payload=self.manager()
        self.api.remote['updatedAt']=iso(NOW-timedelta(minutes=1))
        self.assert_code('remote_version_conflict',lambda:manager.execute('edit_remote',payload))
        manager,payload=self.manager(payload={**self.payload(),'account_id':'999'})
        self.assert_code('remote_target_mismatch',lambda:manager.execute('edit_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_owner_task_proof_payload_and_lease_are_bound_before_network(self):
        manager,payload=self.manager()
        self.db.execute('DELETE FROM central_audit WHERE target_id=?',(manager.task['id'],))
        self.assert_code('owner_command_required',lambda:manager.execute('edit_remote',payload))
        manager,payload=self.manager()
        payload['patch']['due_at']=iso(NOW+timedelta(hours=3))
        self.assert_code('owner_command_required',lambda:manager.execute('edit_remote',payload))
        manager,payload=self.manager()
        self.db.execute('UPDATE central_tasks SET cancel_requested=1 WHERE id=?',(manager.task['id'],))
        self.assert_code('lease_lost',lambda:manager.execute('edit_remote',payload))
        self.assertEqual(self.api.calls,[])

    def test_text_edit_or_unreviewed_asset_replacement_is_rejected_before_reads(self):
        for patch in ({'text':'new body'},{'due_at':iso(NOW+timedelta(hours=2)),'assets':[]},{}):
            manager,payload=self.manager(payload={**self.payload(),'patch':patch})
            self.assert_code('remote_content_edit_requires_review',lambda:manager.execute('edit_remote',payload))
        self.assertEqual(self.api.calls,[])

    def test_schedule_after_evidence_expiry_is_rejected(self):
        manager,payload=self.manager(payload={**self.payload(),'patch':{'due_at':iso(NOW+timedelta(days=3))}})
        self.assert_code('remote_schedule_invalid',lambda:manager.execute('edit_remote',payload))
        self.assertFalse(any(c[0]=='mutation' for c in self.api.calls))

    def test_graphql200_unknown_mutation_quarantines_local_and_is_not_replayed(self):
        manager,payload=self.manager()
        self.api.failure='graphql'
        self.assert_code('external_result_unknown',lambda:manager.execute('edit_remote',payload),uncertain=True)
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?',(self.local['id'],))['status'],'uncertain')
        count=len(self.api.calls)
        self.assert_code('external_result_unknown',lambda:manager.execute('edit_remote',payload),uncertain=True)
        self.assertEqual(len(self.api.calls),count)

    def test_lost_mutation_response_and_unmatched_independent_readback_stay_unknown(self):
        for failure in (AmbiguousDelivery(),):
            manager,payload=self.manager()
            self.api.failure=failure
            self.assert_code('external_result_unknown',lambda:manager.execute('edit_remote',payload),uncertain=True)
        self.db.update_post(self.local['id'],NOW,status='queued')
        self.api.failure=None
        self.api.readback_wrong=True
        manager,payload=self.manager()
        self.assert_code('external_result_unknown',lambda:manager.execute('edit_remote',payload),uncertain=True)

    def test_definitive_rejection_does_not_claim_remote_change_or_local_cancellation(self):
        manager,payload=self.manager('cancel_remote')
        self.api.failure=DefinitiveRejection()
        self.assert_code('provider_rejected',lambda:manager.execute('cancel_remote',payload),uncertain=False)
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?',(self.local['id'],))['status'],'queued')
        count=len(self.api.calls)
        self.assert_code('provider_rejected',lambda:manager.execute('cancel_remote',payload),uncertain=False)
        self.assertEqual(len(self.api.calls),count)

    def test_crash_after_durable_started_marker_never_replays_mutation(self):
        manager,payload=self.manager()
        self.db.execute("INSERT INTO events VALUES(?,?,?,?,?)",(manager._event_id('started'),iso(NOW),'info',
            'central_remote_started',json.dumps({'payload_hash':hashlib.sha256(
                json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()})))
        self.assert_code('external_result_unknown',lambda:manager.execute('edit_remote',payload),uncertain=True)
        self.assertEqual(self.api.calls,[])

    def test_lease_lost_after_remote_mutation_retains_unknown_receipt_without_local_success(self):
        manager,payload=self.manager()
        self.api.after_mutation=lambda:self.db.execute('UPDATE central_tasks SET lease_token=? WHERE id=?',
                                                      (str(uuid.uuid4()),manager.task['id']))
        self.assert_code('external_result_unknown',lambda:manager.execute('edit_remote',payload),uncertain=True)
        self.assertNotEqual(self.db.one('SELECT due_at FROM posts WHERE id=?',(self.local['id'],))['due_at'],payload['patch']['due_at'])

    def test_complete_queue_failure_after_delete_never_marks_cancelled(self):
        manager,payload=self.manager('cancel_remote')
        self.api.after_mutation=lambda:setattr(self.api,'snapshot_error',True)
        self.assert_code('external_result_unknown',lambda:manager.execute('cancel_remote',payload),uncertain=True)
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?',(self.local['id'],))['status'],'uncertain')

    def test_fingerprint_includes_quote_thread_and_asset_identity(self):
        original=remote_fingerprint(REMOTE)
        for mutate in ('quote','asset','thread'):
            post=copy.deepcopy(REMOTE)
            if mutate=='quote':
                post['metadata']['retweet']={'id':'123456','url':'https://x.com/a/status/123456'}
            elif mutate=='asset':
                post['assets']=[{'id':'asset1','mimeType':'image/png','type':'image','source':'https://cdn.example.com/image.png'}]
            else:
                post['metadata'].update(threadCount=1,thread=[{'text':'reply','assets':[]}])
            self.assertNotEqual(remote_fingerprint(post),original)
        self.assertIn('updatedAt',READ)
        self.assertIn('allowedActions',READ)
