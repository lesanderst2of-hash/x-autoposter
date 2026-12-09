"""Offline job/approval/delivery integration with actual PNG bytes and ledgers."""

import copy
import hashlib
import io
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
import uuid

from PIL import Image

from test_system import Base, NOW
from xautoposter import central_content_media as media_flow
from xautoposter.central_config import DEFAULT_CONFIG
from xautoposter.central_content import ContentError, Store as ContentStore, approval_reason
from xautoposter.central_control import Store as ControlStore
from xautoposter.central_media_delivery import DeliveryError, HostedMediaClient
from xautoposter.central_worker import tick
from xautoposter.central_workflow import Workflow, WorkflowError
from xautoposter.content_media import LocalMediaStore, MediaError
from xautoposter.gemini import GeminiError, validate_draft
from xautoposter.util import iso


OWNER = 'owner@example.com'
ORIGIN = 'https://media.example.com'
SECRET = 'offline-only-at-least-32-characters-secret'


def png(color='blue'):
    target=io.BytesIO()
    Image.new('RGB',(16,12),color).save(target,format='PNG')
    return target.getvalue()


class MemoryMediaHTTP:
    """Faithful bounded bytes/receipt surface; no network implementation."""
    def __init__(self):
        self.objects,self.calls={},[]
        self.get_override=None
        self.bad_put_receipt=False

    def send(self,method,url,data=None,headers=None):
        self.calls.append((method,url))
        key=urlsplit(url).path.rsplit('/',1)[-1]
        if method=='GET':
            value=self.get_override if self.get_override is not None else self.objects.get(key)
            return (200,value,{'Content-Type':'image/png'}) if value is not None else (404,b'',{})
        if method=='PUT':
            self.objects[key]=data
            if self.bad_put_receipt:
                return 201,b'not a valid mutation receipt',{}
            result={'code':'media_stored','key':key,'sha256':hashlib.sha256(data).hexdigest(),
                    'size_bytes':len(data),'retain_until':int(headers['X-Media-Retain-Until'])}
            return 201,json.dumps(result).encode(),{}
        if method=='DELETE':
            self.objects.pop(key,None)
            return 200,json.dumps({'code':'media_deleted','key':key}).encode(),{}
        raise AssertionError('Unexpected offline media method')


class CentralMediaIntegrationTests(Base):
    def setUp(self):
        super().setUp()
        # Only this disposable SQL state fixture omits per-commit disk flushes.
        # Image files, actual bytes, transactions and every delivery assertion stay real.
        self.db.execute('PRAGMA synchronous=OFF')
        self.db.execute('PRAGMA journal_mode=MEMORY')
        self.control=ControlStore(self.db)
        self.control.initialize_local()
        self.content=ContentStore(self.db)
        self.content.initialize_local()
        self.now=NOW
        self.cfg=copy.deepcopy(DEFAULT_CONFIG)
        self.cfg['gemini'].update(enabled=True,text_model='offline-text',audit_model='offline-audit',
                                  image_model='offline-image')
        self.cfg['budget'].update(daily_micros=1000000,monthly_micros=10000000,per_call_micros=100000)
        for model in ('offline-text','offline-audit','offline-image'):
            self.cfg['gemini']['rates'][model]={'model':model,'version':'offline-v1','checked_at':'2026-10-26',
                'input_usd_per_million':1,'output_usd_per_million':2,'image_output_usd_per_million':3,
                'max_call_usd':0.05}
        self.control.set_config(value=self.cfg,expected_version=1,operation_id=str(uuid.uuid4()),now=NOW)
        self.control.apply_config(version=2,now=NOW)
        self.control.set_switch(module='global',paused=False,expected_revision=1,operation_id=str(uuid.uuid4()),now=NOW)
        self.environ={'GEMINI_API_KEY':'offline-fixture-only','BUFFER_X_ACCOUNT_ID':'fixture',
                      'BUFFER_CHANNEL_ID':'fixture','CENTRAL_MEDIA_ENABLED':'true'}
        self.buffer.channel,self.buffer._x_account_id='fixture','fixture'
        self.local=LocalMediaStore(Path(self.temp.name).resolve()/'media')
        self.transport=MemoryMediaHTTP()
        self.host=HostedMediaClient(ORIGIN,SECRET,enabled=True,transport=self.transport,
                                   nonce=lambda:uuid.uuid4().hex)
        for name,value in (('local_store',self.local),('hosting',self.host)):
            patcher=patch.object(media_flow,name,return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.image_data=png()
        self.after_image=None
        self.model_calls=[]
        fixture=self

        class OfflineGemini:
            def __init__(inner,key,model,*,budget,**kw):
                inner.model,inner.budget=model,budget

            def charge(inner,operation,category):
                inner.budget.reserve(operation,category,0.05)
                inner.budget.settle(operation,0.0002,{'input_tokens':10,'output_tokens':10})
                fixture.model_calls.append(category)

            def generate(inner,evidence,policy,operation):
                inner.charge(operation,'text')
                draft=validate_draft({'body':'资料提到这项变化仍需要观察。','hashtags':['#观察'],
                    'claims':[{'statement':'这项变化仍需要观察','source_ids':['zhihu:1'],
                               'quotes':[{'source_id':'zhihu:1','text':'这项变化仍需要观察'}]}],
                    'uncertainties':[],'image_prompt':'A simple abstract illustration, no event photograph.',
                    'content_type':'hotspot_explainer'},evidence,policy)
                return {'draft':draft,'cost_status':'confirmed','cost_usd':0.0002}

            def generate_image(inner,prompt,evidence_version,draft_version,operation):
                inner.charge(operation,'image')
                if fixture.after_image:
                    fixture.after_image()
                return {'image_bytes':fixture.image_data,'mime_type':'image/png',
                        'cost_status':'confirmed','cost_usd':0.0002}

            def audit(inner,draft,evidence,operation):
                inner.charge(operation,'audit')
                return {'passed':True,'cost_status':'confirmed','cost_usd':0.0002}

        self.workflow=Workflow(self.control,clock=lambda:self.now,environ=self.environ,pipeline=self.pipeline,
                                gemini_factory=OfflineGemini,config_path=str(Path(self.temp.name)/'central.json'))
        self.source={'platform':'zhihu','external_id':'1','url':'https://www.zhihu.com/question/1',
                     'title':'离线资料','body':'原资料提到，这项变化仍需要观察，不应凭简介推断结果。',
                     'published_at':iso(NOW),'author':'fixture','metrics':{}}
        self.content.put_sources([self.source],NOW)
        self.content.put_topic('media:event','离线媒体主题',{'source_ids':['zhihu:1'],'writable':True},NOW)
        self.evidence=self.content.freeze_evidence('media:event',1,['zhihu:1'],NOW)

    def task(self,kind,payload):
        version=self.control.config_state()['applied_version']
        requested=self.control.enqueue_task(kind=kind,payload=payload,actor=OWNER,config_version=version,
                        operation_id=str(uuid.uuid4()),now=self.now)
        task=self.control.claim(now=self.now,lease_seconds=300,kinds=[kind])
        self.assertEqual(task['id'],requested['task_id'])
        return task

    def run_job(self,kind,row=None,**payload):
        if row:
            payload={'draft_id':row['id'],'expected_revision':row['revision'],**payload}
        task=self.task(kind,payload)
        try:
            result=self.workflow.execute(task)
        except Exception:
            self.control.finish_result(task_id=task['id'],lease_token=task['lease_token'],now=self.now,
                                       error_code='task_failed')
            raise
        self.control.finish_result(task_id=task['id'],lease_token=task['lease_token'],now=self.now,result=result)
        return result

    def apply_config(self,value):
        state=self.control.config_state()
        receipt=self.control.set_config(value=value,expected_version=state['desired_version'],
                                       operation_id=str(uuid.uuid4()),now=self.now)
        self.control.apply_config(version=receipt['desired_version'],now=self.now)

    def text(self):
        result=self.run_job('generate_text',evidence_id=self.evidence['id'])
        return self.content.current(result['draft_id'])

    def image(self,row):
        result=self.run_job('generate_image',row)
        return self.content.current(row['id']),self.content.asset(result['asset_id'])

    def ready_image(self,*,audit=True):
        row=self.text()
        row,asset=self.image(row)
        self.run_job('host_media',row,media_id=asset['id'])
        self.run_job('review_image',row,media_id=asset['id'],content_hash=asset['sha256'],force=True)
        row=self.content.current(row['id'])
        if audit:
            self.run_job('audit_text',row)
        return row,self.content.asset(asset['id'])

    def approve(self,row):
        return self.run_job('approve_draft',row,account_id='fixture',channel_id='fixture')

    def assert_code(self,expected,exception,call):
        with self.assertRaises(exception) as caught:
            call()
        self.assertEqual(caught.exception.code,expected)
        return caught.exception

    def test_generation_hosting_visual_review_reaudit_owner_approval_and_actual_delivery(self):
        row=self.text()
        self.run_job('audit_text',row)
        row,asset=self.image(row)
        self.assertEqual(row['revision'],2)
        self.assertTrue(asset['pixels_verified'])
        self.assertEqual(self.local.read(asset,now=self.now),self.image_data)
        self.assertIsNone(row['media'][0]['binding'])
        self.assertTrue(self.content.asset_referenced(asset['id']))
        self.assertEqual(len(self.transport.calls),0)
        self.run_job('host_media',row,media_id=asset['id'])
        hosted=self.content.asset(asset['id'])
        self.assertEqual(hosted['hosting_status'],'verified')
        self.assertEqual([method for method,_ in self.transport.calls],['PUT','GET'])
        self.assertEqual(self.content.current(row['id'])['revision'],2)
        self.run_job('review_image',row,media_id=asset['id'],content_hash=asset['sha256'],force=True)
        reviewed=self.content.current(row['id'])
        binding=reviewed['media'][0]['binding']
        self.assertEqual(reviewed['revision'],3)
        self.assertEqual(binding['draft_version'],3)
        self.assertEqual(binding['sha256'],hosted['sha256'])
        self.assertEqual(binding['pixel_sha256'],hosted['pixel_sha256'])
        self.assertEqual(binding['evidence_hash'],self.evidence['hash'])
        self.assertEqual(binding['reviewed_by'],OWNER)
        self.assert_code('matching_independent_audit_required',ContentError,lambda:self.approve(reviewed))
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'],0)
        self.run_job('audit_text',reviewed)
        result=self.approve(reviewed)
        post=self.db.one('SELECT * FROM posts WHERE id=?',(result['post_id'],))
        self.assertEqual(post['status'],'ready')
        self.assertIsNone(approval_reason(self.pipeline,post,self.now))
        refs=self.db.rows('SELECT revision FROM central_asset_refs WHERE asset_id=? ORDER BY revision',(asset['id'],))
        self.assertEqual([ref['revision'] for ref in refs],[2,3])
        delivered=media_flow.delivery_assets(self.db,post,NOW+timedelta(hours=2),self.now,
                                             store=self.local,client=self.host)
        self.assertEqual(delivered,[{'type':'image','url':hosted['public_url'],
                          'alt_text':'AI 生成的示意图，非事件现场照片'}])
        self.assertEqual(self.model_calls,['text','audit','image','audit'])
        self.assertTrue(all(row['state']=='settled' for row in self.control.budget_state()))

    def test_host_and_audit_never_substitute_for_actual_owner_image_confirmation(self):
        row=self.text()
        row,asset=self.image(row)
        self.run_job('host_media',row,media_id=asset['id'])
        self.run_job('audit_text',row)
        self.assert_code('image_review_required',ContentError,lambda:self.approve(row))
        for wrong_hash,force in ((asset['sha256'],False),('0'*64,True)):
            self.assert_code('image_review_required',ContentError,lambda:self.run_job(
                'review_image',row,media_id=asset['id'],content_hash=wrong_hash,force=force))
        self.assertIsNone(self.content.current(row['id'])['media'][0]['binding'])
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'],0)

    def test_approval_requires_live_remote_pixel_hash_not_prior_successful_host_receipt(self):
        row,_=self.ready_image()
        self.transport.get_override=png('red')
        self.assert_code('remote_media_hash_mismatch',DeliveryError,lambda:self.approve(row))
        self.assertEqual(self.content.current(row['id'])['status'],'editing')
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'],0)

    def test_delivery_rechecks_pixels_and_expiry_after_owner_approval(self):
        row,asset=self.ready_image()
        result=self.approve(row)
        post=self.db.one('SELECT * FROM posts WHERE id=?',(result['post_id'],))
        self.transport.get_override=png('red')
        self.assert_code('remote_media_hash_mismatch',DeliveryError,lambda:media_flow.delivery_assets(
            self.db,post,NOW+timedelta(hours=2),self.now,store=self.local,client=self.host))
        self.transport.get_override=None
        self.assert_code('asset_expired',DeliveryError,lambda:media_flow.delivery_assets(
            self.db,post,NOW+timedelta(days=4),self.now,store=self.local,client=self.host))
        short_url=self.host.signed_url(asset,expires_at=NOW+timedelta(minutes=5),now=self.now)
        self.content.put_asset({**asset,'public_url':short_url},self.now)
        self.assert_code('media_url_expiry_invalid',DeliveryError,lambda:media_flow.delivery_assets(
            self.db,post,NOW+timedelta(hours=2),self.now,store=self.local,client=self.host))
        self.assertEqual(post['status'],'ready')

    def test_draft_edit_invalidates_visual_binding_and_reaudit_cannot_repair_it(self):
        row,asset=self.ready_image()
        self.run_job('edit_draft',row,body=row['body']+'暂不判断最终结果。')
        edited=self.content.current(row['id'])
        self.assertEqual(edited['revision'],row['revision']+1)
        self.run_job('audit_text',edited)
        self.assert_code('image_review_required',ContentError,lambda:self.approve(edited))
        self.run_job('review_image',edited,media_id=asset['id'],content_hash=asset['sha256'],force=True)
        reviewed=self.content.current(row['id'])
        self.assertEqual(reviewed['media'][0]['binding']['draft_version'],reviewed['revision'])
        self.assert_code('matching_independent_audit_required',ContentError,lambda:self.approve(reviewed))
        self.run_job('audit_text',reviewed)
        self.assertEqual(self.approve(reviewed)['status'],'ready')

    def test_explicit_text_fallback_is_new_revision_reaudit_and_keeps_historical_asset_refs(self):
        row,asset=self.ready_image()
        self.run_job('edit_draft',row,image_policy='none')
        fallback=self.content.current(row['id'])
        self.assertEqual(fallback['revision'],row['revision']+1)
        self.assertEqual(fallback['media'],[])
        self.assertEqual(fallback['image_policy'],'none')
        self.assert_code('matching_independent_audit_required',ContentError,lambda:self.approve(fallback))
        self.run_job('audit_text',fallback)
        result=self.approve(fallback)
        post=self.db.one('SELECT * FROM posts WHERE id=?',(result['post_id'],))
        self.assertEqual(json.loads(post['evidence_json'])['media'],[])
        self.assertTrue(self.content.asset_referenced(asset['id']))
        calls=len(self.transport.calls)
        self.assert_code('asset_in_use',MediaError,lambda:self.local.delete(asset,is_referenced=self.content.asset_referenced))
        self.assert_code('asset_in_use',DeliveryError,lambda:self.host.delete(
            asset,is_referenced=self.content.asset_referenced,now=self.now))
        self.assertEqual(len(self.transport.calls),calls)
        self.assertTrue((self.local.root/asset['storage_key']).is_file())

    def test_text_fallback_still_rejects_body_that_depends_on_a_now_removed_image(self):
        row,_=self.ready_image()
        self.run_job('edit_draft',row,image_policy='none',body=row['body']+' See the image for details.')
        fallback=self.content.current(row['id'])
        self.assertEqual(fallback['media'],[])
        self.run_job('audit_text',fallback)
        self.assert_code('text_depends_on_image',ContentError,lambda:self.approve(fallback))
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'],0)

    def test_generation_cannot_store_non_image_bytes_or_leave_a_new_draft_revision(self):
        row=self.text()
        self.image_data=b'not a real image'
        self.assert_code('image_decode_failed',MediaError,lambda:self.image(row))
        self.assertEqual(self.content.current(row['id'])['revision'],1)
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM central_assets')['n'],0)
        self.assertEqual(self.transport.calls,[])

    def test_source_change_after_review_prevents_owner_approval_before_any_media_delivery(self):
        row,_=self.ready_image()
        self.content.put_sources([{**self.source,'body':self.source['body']+'来源修改。'}],NOW)
        calls=len(self.transport.calls)
        self.assert_code('source_changed',ContentError,lambda:self.approve(row))
        self.assertEqual(len(self.transport.calls),calls)
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'],0)

    def test_cancel_requested_after_image_provider_returns_cannot_commit_a_new_asset_or_revision(self):
        row=self.text()
        task=self.task('generate_image',{'draft_id':row['id'],'expected_revision':row['revision']})
        self.after_image=lambda:self.db.execute('UPDATE central_tasks SET cancel_requested=1 WHERE id=?',(task['id'],))
        self.assert_code('lease_lost',WorkflowError,lambda:self.workflow.execute(task))
        self.assertEqual(self.content.current(row['id'])['revision'],row['revision'])
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM central_assets')['n'],0)
        self.assertEqual(self.model_calls,['text','image'])
        self.assertTrue(all(entry['state']=='settled' for entry in self.control.budget_state()))

    def test_worker_records_unknown_hosting_receipt_without_replaying_upload_or_model_generation(self):
        row=self.text()
        row,asset=self.image(row)
        self.transport.bad_put_receipt=True
        queued=self.control.enqueue_task(kind='host_media',payload={'draft_id':row['id'],
            'expected_revision':row['revision'],'media_id':asset['id']},actor=OWNER,config_version=2,
            operation_id=str(uuid.uuid4()),now=self.now)
        with patch('xautoposter.central_observability.observe',return_value={}):
            tick(self.control,clock=lambda:self.now,workflow=self.workflow,kinds=['host_media'])
            calls=len(self.transport.calls)
            tick(self.control,clock=lambda:self.now,workflow=self.workflow,kinds=['host_media'])
        saved=self.control.task(queued['task_id'])
        self.assertEqual(saved['status'],'uncertain')
        self.assertEqual(saved['error_code'],'external_result_unknown')
        self.assertEqual([method for method,_ in self.transport.calls],['PUT'])
        self.assertEqual(len(self.transport.calls),calls)
        self.assertEqual(self.model_calls,['text','image'])
        self.assertIsNone(self.content.asset(asset['id']).get('hosting_status'))
        self.assertIsNone(self.content.current(row['id'])['media'][0]['binding'])

    def test_latest_same_revision_failed_reaudit_revokes_prior_pass_until_new_audit_passes(self):
        row=self.text()
        self.run_job('audit_text',row)
        original=self.workflow.gemini_factory

        class FailedReaudit(original):
            def audit(inner,draft,evidence,operation):
                inner.charge(operation,'audit')
                return {'passed':False,'cost_status':'confirmed','cost_usd':0.0002}

        self.workflow.gemini_factory=FailedReaudit
        self.assertFalse(self.run_job('audit_text',row)['passed'])
        self.assert_code('matching_independent_audit_required',ContentError,lambda:self.approve(row))
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'],0)
        self.workflow.gemini_factory=original
        self.assertTrue(self.run_job('audit_text',row)['passed'])
        self.assertEqual(self.approve(row)['status'],'ready')

    def test_approved_draft_audit_and_image_jobs_are_rejected_before_any_paid_attempt(self):
        row=self.text()
        self.run_job('audit_text',row)
        self.approve(row)
        approved=self.content.current(row['id'])
        calls,budget_rows=len(self.model_calls),len(self.control.budget_state())
        for kind in ('audit_text','generate_image'):
            with self.subTest(kind=kind):
                with self.assertRaises((WorkflowError,ContentError)):
                    self.run_job(kind,approved)
                self.assertEqual(len(self.model_calls),calls)
                self.assertEqual(len(self.control.budget_state()),budget_rows)
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM central_assets')['n'],0)

    def test_frozen_draft_audit_and_image_jobs_are_rejected_before_any_paid_attempt(self):
        row=self.text()
        self.run_job('freeze_draft',row,force=True)
        frozen=self.content.current(row['id'])
        self.assertTrue(frozen['frozen'])
        calls,budget_rows=len(self.model_calls),len(self.control.budget_state())
        for kind in ('audit_text','generate_image'):
            with self.subTest(kind=kind):
                with self.assertRaises((WorkflowError,ContentError)):
                    self.run_job(kind,frozen)
                self.assertEqual(len(self.model_calls),calls)
                self.assertEqual(len(self.control.budget_state()),budget_rows)

    def assert_content_policy_change_requires_matching_review(self,changes):
        row=self.text()
        self.run_job('audit_text',row)
        changed=copy.deepcopy(self.cfg)
        changed['gemini'].update(changes)
        self.apply_config(changed)
        with self.assertRaises((ContentError,GeminiError)) as caught:
            self.approve(row)
        self.assertIn(caught.exception.code,{'invalid_hashtags','matching_independent_audit_required'})
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'],0)
        # Return to exactly the reviewed content rules, with a newer config
        # version, so the approval can then be tested against another change.
        self.apply_config(self.cfg)
        result=self.approve(row)
        post=self.db.one('SELECT * FROM posts WHERE id=?',(result['post_id'],))
        self.assertIsNone(approval_reason(self.pipeline,post,self.now))
        self.apply_config(changed)
        self.assertIsNotNone(approval_reason(self.pipeline,post,self.now))
        self.assertEqual(post['status'],'ready')

    def test_hashtag_policy_change_invalidates_old_audit_and_existing_approved_inventory(self):
        self.assert_content_policy_change_requires_matching_review({'min_hashtags':2})

    def test_audit_model_change_invalidates_old_audit_and_existing_approved_inventory(self):
        self.assert_content_policy_change_requires_matching_review({'audit_model':'offline-new-audit'})

    def test_budget_only_change_keeps_review_and_approval_valid_with_current_task_config(self):
        row=self.text()
        self.run_job('audit_text',row)
        changed=copy.deepcopy(self.cfg)
        changed['budget'].update(daily_micros=2000000,monthly_micros=20000000)
        self.apply_config(changed)
        result=self.approve(row)
        post=self.db.one('SELECT * FROM posts WHERE id=?',(result['post_id'],))
        self.assertIsNone(approval_reason(self.pipeline,post,self.now))
        changed['budget']['daily_micros']=1500000
        self.apply_config(changed)
        self.assertIsNone(approval_reason(self.pipeline,post,self.now))
