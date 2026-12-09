/* Explicitly isolated local PostgreSQL contract test; never uses DATABASE_URL. */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import postgres from 'postgres';
import {createStudioService,sha} from '../studio-service.mjs';
const url=process.env.TEST_STUDIO_DATABASE_URL;
test('real PostgreSQL editor RLS: create, revise, block paid queue, revise and readback', {skip:!url},async()=>{
  const parsed=new URL(url);
  assert.ok(['127.0.0.1','localhost','[::1]'].includes(parsed.hostname),'isolated loopback test server required');
  assert.match(parsed.pathname,/^\/studio_[a-z0-9_]+$/,'explicit studio_* test database required');
  const sql=postgres(url,{max:1,prepare:false,onnotice:()=>{}});
  try{
    assert.equal((await sql`SELECT count(*)::integer AS n FROM pg_namespace WHERE nspname='xautoposter'`)[0].n,0,'separate database with no publisher data');
    await sql`DROP SCHEMA IF EXISTS xstudio CASCADE`;
    await sql.unsafe(await fs.readFile(new URL('../../sql/content-workbench-install.sql',import.meta.url),'utf8'));
    const now=new Date(),expires=new Date(now.getTime()+3600000),id=crypto.randomUUID();
    const raw={version:1,source_job_id:'fixture',policy_hash:'a'.repeat(64),cluster:{content_type:'tool_review'},writing_instructions:'仅用所给资料，不编造事实。',news:[{id:'s1',title:'工具说明',summary:'这个工具支持在本地查看源代码和依赖关系。',url:'https://example.com/tool',publisher:'官方文档',published_at:now.toISOString()}]};
    const body=JSON.stringify(raw);
    await sql`INSERT INTO xstudio.studio_briefs(id,version,source_job_id,policy_hash,source_digest,title,content_type,brief_json,created_at,expires_at) VALUES(${id},1,'fixture',${raw.policy_hash},${await sha(body)},'工具说明','tool_review',${body},${now.toISOString()},${expires.toISOString()})`;
    const env={CONTENT_WORKBENCH_ENABLED:'true',CONTENT_WORKBENCH_REVIEW_ENABLED:'true',HYPERDRIVE_CACHE_DISABLED:'true',HYPERDRIVE:{connectionString:url}};
    const service=createStudioService(env),p={sub:'owner',scopes:['studio:read','studio:write'],producer:'chatgpt'};
    const input={operation_id:crypto.randomUUID(),brief_id:id,draft_id:null,expected_revision:0,text:'先看清源代码和依赖，再决定要不要装。',claims:[{statement:'可以在本地查看源代码。',source_id:'s1',quote:'这个工具支持在本地查看源代码和依赖关系'}]};
    const first=await service.saveDraft(input,p);assert.equal(first.draft.status,'editing');
    assert.deepEqual(await service.saveDraft(input,p),first);
    const second=await service.saveDraft({...input,operation_id:crypto.randomUUID(),draft_id:first.draft.id,expected_revision:1,text:'装之前先看依赖图，比装完再排查省心。'},p);assert.equal(second.draft.revision,2);
    await assert.rejects(service.requestReview({operation_id:crypto.randomUUID(),draft_id:first.draft.id,expected_revision:2},{...p,producer:'console'}),e=>e.code==='manual_chat_only');
    // Synthetic worker outcome; validates column/RLS boundaries, not an AI receipt.
    await sql`UPDATE xstudio.studio_drafts SET status='rejected',rejection_code='independent_audit_rejected',reviewed_at=${now.toISOString()},audit_usage_id=${crypto.randomUUID()} WHERE id=${first.draft.id}`;
    const third=await service.saveDraft({...input,operation_id:crypto.randomUUID(),draft_id:first.draft.id,expected_revision:2},p);
    assert.equal(third.draft.revision,3);assert.equal(third.draft.rejection_code,null);assert.equal(third.draft.audit_usage_id,null);
    const detail=await service.getDraftStatus({draft_id:first.draft.id},p);assert.equal(detail.revisions.length,3);
    const resumed=await service.getBrief({candidate_id:id},p);
    assert.equal(resumed.draft.id,first.draft.id);assert.equal(resumed.continuation.save_context.expected_revision,3);
    assert.equal(resumed.revisions.length,0);assert.equal(resumed.continuation.can_save,true);
    const found=await service.listCandidates({query:'依赖关系',limit:1},p);
    assert.equal(found.briefs.length,1);assert.equal(found.briefs[0].id,id);
    const reader={...p,scopes:['studio:read']};
    assert.equal((await service.getBrief({candidate_id:id},reader)).continuation.can_save,false);
    assert.equal((await service.dashboard(p)).capabilities.mcp_status,'draft_received');
    await assert.rejects(sql.begin(async tx=>{await tx`SET LOCAL ROLE xstudio_editor`;await tx`UPDATE xstudio.studio_drafts SET status='approved' WHERE id=${first.draft.id}`;}),e=>e.code==='42501');
    await assert.rejects(sql.begin(async tx=>{await tx`SET LOCAL ROLE xstudio_editor`;await tx`UPDATE xstudio.studio_drafts SET approval_post_id=${crypto.randomUUID()} WHERE id=${first.draft.id}`;}),e=>e.code==='42501');
    await assert.rejects(sql.begin(async tx=>{await tx`SET LOCAL ROLE xstudio_editor`;await tx`DELETE FROM xstudio.studio_drafts WHERE id=${first.draft.id}`;}),e=>e.code==='42501');
    assert.equal((await sql`SELECT count(*)::integer AS n FROM xstudio.studio_operations`)[0].n,3);
    // Exercise the actual manual-chat receipt join, not only a query-shaped mock.
    const manualId=crypto.randomUUID(),manual={...raw,
      cluster:{key:'manual_sources:plugin-contract',label:'待选素材包',content_type:'manual_selection',news_ids:['s1']},
      content_strategy:{mode:'manual_chat_sources_v1',eligibility:'source_only',api_rank:'not_requested'}};
    const manualBody=JSON.stringify(manual);
    await sql`INSERT INTO xstudio.studio_briefs(id,version,source_job_id,policy_hash,source_digest,title,content_type,brief_json,created_at,expires_at) VALUES(${manualId},1,'fixture',${manual.policy_hash},${await sha(manualBody)},'待选素材包','manual_selection',${manualBody},${now.toISOString()},${expires.toISOString()})`;
    const selected={title:'先看清工具的依赖边界',content_type:'tool_review',news_ids:['s1'],reason:'给读者一个可核对的安装前细节。'};
    const unused=await service.getBrief({candidate_id:manualId},p);assert.equal(unused.continuation.save_context.selection_required,true);
    const saved=await service.saveDraft({...input,brief_id:manualId,operation_id:crypto.randomUUID(),selection:selected},p);
    const opened=await service.getBrief({candidate_id:manualId},p);
    assert.equal(opened.draft.id,saved.draft.id);assert.deepEqual(opened.selection,selected);
    const phone=(await service.dashboard(p)).drafts.find(d=>d.id===saved.draft.id);
    assert.equal(phone.title,selected.title);assert.equal(phone.content_type,selected.content_type);assert.deepEqual(phone.selection,selected);
    assert.equal((await service.findDrafts({query:selected.title},p)).drafts[0].id,saved.draft.id);
  }finally{await sql.end({timeout:2});}
});
