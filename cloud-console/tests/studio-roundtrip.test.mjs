/* Python source pack -> JS chat selection/save -> Python/JS private readback; disposable local DB only. */
import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {createStudioService} from '../studio-service.mjs';
const url=process.env.TEST_STUDIO_ROUNDTRIP_DATABASE_URL;
test('cross-language unranked source, selection and private draft without model calls', {skip:!url},async()=>{
  assert.equal(url,'postgresql://test@127.0.0.1:55439/studio_test','explicit disposable local fixture required');
  const root=fileURLToPath(new URL('../../',import.meta.url));
  const python=process.env.TEST_PYTHON_BINARY||'python3';
  const fixture=mode=>JSON.parse(execFileSync(python,['tests/content_workbench_pg_fixture.py',mode],{
    cwd:root,encoding:'utf8',timeout:30000,env:{...process.env,TEST_DATABASE_URL:url}}));
  assert.equal(fixture('reset').reset,true);
  const seed=fixture('chat-seed');assert.equal(seed.fixture,true);
  const service=createStudioService({CONTENT_WORKBENCH_ENABLED:'true',CONTENT_WORKBENCH_REVIEW_ENABLED:'true',
    HYPERDRIVE_CACHE_DISABLED:'true',HYPERDRIVE:{connectionString:url}},{clock:()=>seed.clock_ms});
  const chat={sub:'offline-owner',scopes:['studio:read','studio:write'],producer:'chatgpt'};
  const payload={operation_id:crypto.randomUUID(),brief_id:seed.brief_id,draft_id:null,
    expected_revision:0,text:seed.text,claims:seed.claims,selection:seed.selection};
  const first=await service.saveDraft(payload,chat);
  assert.equal(first.draft.status,'editing');
  const revised=await service.saveDraft({...payload,operation_id:crypto.randomUUID(),
    draft_id:first.draft.id,expected_revision:1},chat);
  assert.equal(revised.draft.revision,2);
  const request={operation_id:crypto.randomUUID(),draft_id:first.draft.id,expected_revision:2};
  await assert.rejects(service.requestReview(request,{...chat,producer:'console'}),e=>e.code==='manual_chat_only');
  const detail=await service.getDraftStatus({draft_id:first.draft.id},chat);
  assert.equal(detail.draft.status,'editing');assert.equal(detail.draft.revision,2);
  assert.deepEqual(detail.selection,seed.selection);assert.equal(detail.brief.api_rank,'not_requested');
  const back=fixture('readback');assert.equal(back.ready.length,0);assert.equal(back.usage.length,0);
  assert.equal(back.drafts[0].approval_post_id,null);assert.equal(back.drafts[0].audit_usage_id,null);
  assert.equal(seed.supply.ai_calls,0);assert.equal(seed.supply.publications,0);

});
