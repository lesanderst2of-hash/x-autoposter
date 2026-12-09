import test from 'node:test';
import assert from 'node:assert/strict';
import {createStudioService,sha} from '../studio-service.mjs';

const NOW=Date.parse('2026-10-25T01:00:00Z');
const P={sub:'owner',scopes:['studio:read'],producer:'chatgpt'};
const ENV={CONTENT_WORKBENCH_ENABLED:'true',HYPERDRIVE_CACHE_DISABLED:'true',HYPERDRIVE:{connectionString:'test'},CONSOLE_ORIGIN:'https://console.example.com'};
const id=(kind,n)=>`${kind}0000000-0000-4000-8000-${String(n).padStart(12,'0')}`;

async function fixture({count=1,publication=false}={}) {
  const state={drafts:[],briefs:[],publications:[],operations:[],calls:[],modes:[],throwRead:false};
  for(let i=1;i<=count;i++) {
    const raw={version:1,policy_hash:'a'.repeat(64),cluster:{content_type:'tool_review'},writing_instructions:'保留一手信息。',news:[{id:'source-'+i,title:'项目来源',summary:'这是可核对的具体功能说明。',url:'https://example.com/source/'+i,publisher:'官方',published_at:'2026-10-25T00:00:00Z'}]};
    const brief_json=JSON.stringify(raw),brief={id:id('1',i),version:1,title:'工具 '+i,content_type:'tool_review',source_job_id:'private-job-'+i,policy_hash:raw.policy_hash,source_digest:await sha(brief_json),brief_json,created_at:'2026-10-25T00:30:00Z',expires_at:'2026-10-25T03:00:00Z'};
    const body='先核对工具的功能，再决定是否尝试。'+i;
    state.briefs.push(brief);
    state.drafts.push({id:id('2',i),brief_id:brief.id,version:1,current_revision:1,status:'editing',created_at:'2026-10-25T00:31:00Z',updated_at:'2026-10-25T00:31:00Z',body,claims_json:'[]',content_hash:await sha(body),producer:'chatgpt',brief_row:brief,private_metadata:'must-not-leak'});
  }
  async function tx(strings,...values) {
    const q=strings.join('?').replace(/\s+/g,' ').trim();state.calls.push({q,values});
    if(q.startsWith('SET LOCAL'))return [];
    if(state.throwRead)throw Error('database unavailable');
    if(q.startsWith('SELECT * FROM studio_briefs WHERE expires_at>'))return state.briefs.filter(b=>Date.parse(b.expires_at)>NOW).slice(0,values.at(-1));
    if(q.includes('row_to_json(b) AS brief_row'))return state.drafts.slice(0,values.at(-1)).map(d=>({...d,
      selection_receipt:state.operations.filter(o=>o.draft_id===d.id&&o.status==='complete'&&['create','revise'].includes(o.kind)).find(o=>{const r=JSON.parse(o.response_json);return String(r?.draft?.revision??r?.revision)===String(d.current_revision);})?.response_json??null,
      ...(q.includes('row_to_json(p) AS publication_row')?{publication_row:state.publications.filter(p=>p.draft_id===d.id&&p.revision===d.current_revision).slice(0,1)[0]??null}:{})}));
    if(q.startsWith('SELECT id,revision,status,payload_json,result_json,updated_at FROM studio_publications'))return state.publications.filter(p=>p.draft_id===values[0]&&p.revision===values[1]).slice(0,1);
    throw Error('unexpected SQL: '+q);
  }
  const connect=async()=>({begin:async(mode,fn)=>{state.modes.push(mode);return fn(tx);},end:async()=>{}});
  return {state,service:createStudioService({...ENV,...(publication?{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'}:{})},{connect,clock:()=>NOW})};
}

async function manualFixture() {
  const f=await fixture(),brief=f.state.briefs[0],raw=JSON.parse(brief.brief_json),draft=f.state.drafts[0];
  raw.source_job_id=brief.source_job_id;
  raw.content_strategy={mode:'manual_chat_sources_v1',eligibility:'source_only',api_rank:'not_requested'};
  raw.cluster={key:'manual_sources:one',label:'待聊天选题',content_type:'manual_selection',news_ids:raw.news.map(n=>n.id)};
  brief.content_type='manual_selection';brief.brief_json=JSON.stringify(raw);brief.source_digest=await sha(brief.brief_json);
  const selection={title:'GPT选定的具体讨论角度',content_type:'hot_take',news_ids:raw.news.map(n=>n.id),reason:'结合来源提出具体疑点。'};
  const response={draft:{id:draft.id,brief_id:brief.id,revision:1},selection};
  f.state.operations.push({draft_id:draft.id,status:'complete',kind:'create',response_json:JSON.stringify(response)});
  return {...f,response,selection};
}

test('ordinary reader receives a bounded summary without production authority or inferred state',async()=>{
  const {state,service}=await fixture();
  const result=await service.workbenchOverview({},P);
  assert.equal(result.read_status,'ok');assert.equal(result.scope,'private_workbench_recent_window');
  assert.deepEqual(result.production,{posting_paused:null,comment_paused:null,daily_target:null,budget:null,scheduler:null,reason:'outside_studio_read_scope'});
  assert.equal(result.capabilities.save_drafts,false);assert.equal(result.capabilities.publication_permission,'not_checked');
  assert.equal(result.drafts.items[0].can_edit,false);assert.equal(result.drafts.items[0].edit_blocked_reason,'read_only');
  assert.deepEqual(state.modes,['read only']);assert.ok(state.calls.some(c=>c.q==='SET LOCAL ROLE xstudio_reader'));
  assert.ok(!state.calls.some(c=>/xautoposter|control|api_usage|budget|INSERT|UPDATE|DELETE|xstudio_editor/.test(c.q)));
  assert.equal(result.model_api_calls,0);assert.equal(result.drafts.counts_by_status.editing,1);
});

test('summary omits full source packs, saved claims, raw SQL fields and draft body',async()=>{
  const {service}=await fixture();const result=await service.findDrafts({},P),draft=result.drafts[0];
  assert.equal(draft.revision,1);assert.equal(draft.brief_expires_at,'2026-10-25T03:00:00Z');
  assert.equal(draft.console_url,'https://console.example.com/studio#draft='+draft.id);
  for(const key of ['text','claims','brief_row','brief_json','private_metadata','body','search_text','content_hash','source_job_id'])assert.equal(draft[key],undefined);
  assert.equal(draft.publication,null);assert.equal(draft.publication_lookup,'disabled');
});

test('query and status filters use current effective state and literal matching',async()=>{
  const {state,service}=await fixture({count:3});state.drafts[1].status='rejected';state.drafts[2].brief_row.expires_at='2026-10-25T00:59:00Z';
  assert.equal((await service.findDrafts({query:'工具 2',status:'rejected'},P)).drafts[0].id,id('2',2));
  assert.equal((await service.findDrafts({query:'工具 2',status:'editing'},P)).drafts.length,0);
  const expired=await service.findDrafts({status:'expired'}, {...P,scopes:['studio:read','studio:write']});
  assert.equal(expired.drafts.length,1);assert.equal(expired.drafts[0].stored_status,'editing');assert.equal(expired.drafts[0].can_edit,false);assert.equal(expired.drafts[0].edit_blocked_reason,'source_expired');
  const literal=await service.findDrafts({query:"%' OR 1=1 --"},P);assert.equal(literal.matched_in_window,0);
  assert.ok(!state.calls.some(c=>c.q.includes('OR 1=1')));
});

test('search reads full body while preview stays within 240 unicode characters',async()=>{
  const {state,service}=await fixture();state.drafts[0].body='🙂'.repeat(250)+'SOME Rare Term';state.drafts[0].content_hash=await sha(state.drafts[0].body);
  const result=await service.findDrafts({query:'some rare term'},P);assert.equal(result.drafts.length,1);
  assert.equal(Array.from(result.drafts[0].text_preview).length,240);assert.equal(result.drafts[0].text_truncated,true);
});

test('write eligibility is source and state aware but never publication permission',async()=>{
  const {state,service}=await fixture({count:3});state.drafts[1].status='approved';state.drafts[2].approval_post_id=id('4',1);
  const result=await service.findDrafts({}, {...P,scopes:['studio:read','studio:write']});
  assert.equal(result.drafts[0].can_edit,true);assert.equal(result.drafts[1].can_edit,false);assert.equal(result.drafts[2].can_edit,false);
  assert.ok(result.drafts.every(d=>d.can_publish===undefined));
});

test('expired source does not erase an already approved or unknown delivery state',async()=>{
  const {state,service}=await fixture({count:2});state.drafts[0].status='approved';state.drafts[1].status='unknown';
  for(const d of state.drafts)d.brief_row.expires_at='2026-10-25T00:00:00Z';
  const result=await service.findDrafts({},P);assert.deepEqual(result.drafts.map(d=>d.status),['approved','unknown']);
  assert.ok(result.drafts.every(d=>d.source_expired&&!d.can_edit));
});

test('more than fifty rows clearly mark totals unknown and cap returned items',async()=>{
  const {service}=await fixture({count:55});const overview=await service.workbenchOverview({},P);
  assert.equal(overview.drafts.items.length,5);assert.equal(overview.candidates.items.length,5);
  assert.equal(overview.drafts.observed_count,50);assert.equal(overview.drafts.total_count,null);assert.equal(overview.drafts.has_more,true);
  assert.equal(overview.candidates.total_count,null);assert.equal(overview.candidates.has_more,true);assert.equal(overview.window.counts_scope,'observed_window_only');
  const search=await service.findDrafts({query:'工具',limit:20},P);
  assert.equal(search.drafts.length,20);assert.equal(search.matched_in_window,50);assert.equal(search.total_matches,null);assert.equal(search.more_matches_in_window,true);assert.equal(search.window.has_older_drafts,true);
  const absent=await service.findDrafts({query:'工具 55'},P);assert.equal(absent.drafts.length,0);assert.equal(absent.total_matches,null);
});

test('empty available workbench is known empty without asserting production is paused or healthy',async()=>{
  const {service}=await fixture({count:0});const result=await service.workbenchOverview({},P);
  assert.equal(result.drafts.total_count,0);assert.equal(result.candidates.total_count,0);assert.equal(result.production.posting_paused,null);
  assert.equal(result.production.budget,null);assert.equal(result.healthy,undefined);
});

test('missing scope, malformed arguments and credential-like queries fail before database access',async()=>{
  const {state,service}=await fixture();
  await assert.rejects(service.findDrafts({}, {...P,scopes:[]}),e=>e.code==='scope_required');
  await assert.rejects(service.workbenchOverview({all_production:true},P),e=>e.code==='invalid_overview_payload');
  for(const input of [null,[],{query:123},{query:'password=do-not-log'},{query:'x'.repeat(201)},{status:'published'},{limit:21},{limit:0},{limit:1.5},{publish:true}])await assert.rejects(service.findDrafts(input,P));
  assert.equal(state.calls.length,0);
});

test('read and source integrity failures propagate instead of looking like an empty healthy queue',async()=>{
  const {state,service}=await fixture();state.throwRead=true;await assert.rejects(service.workbenchOverview({},P));
  state.throwRead=false;state.briefs[0].brief_json+=' ';await assert.rejects(service.findDrafts({},P),e=>e.code==='source_integrity_failed');
});

test('publication summary reads only current revision and requires an actual identity receipt',async()=>{
  const {state,service}=await fixture({publication:true});const draftId=state.drafts[0].id;
  const payload_json=JSON.stringify({target:{account_id:'123456',channel_id:'channel-1'}});
  state.publications.push({id:id('3',1),draft_id:draftId,revision:0,status:'ready',payload_json,result_json:JSON.stringify({status:'published',delivery_verified:true,account_id:'123456',channel_id:'channel-1',x_url:'https://x.com/123456/status/123456789'}),updated_at:'2026-10-25T00:50:00Z'});
  let draft=(await service.findDrafts({},P)).drafts[0];assert.equal(draft.publication,null);assert.equal(draft.publication_lookup,'none_for_current_revision');
  state.publications.push({...state.publications[0],id:id('3',2),revision:1,result_json:JSON.stringify({status:'published',x_url:'https://x.com/123456/status/123456789'})});
  draft=(await service.findDrafts({},P)).drafts[0];assert.equal(draft.publication.status,'awaiting_delivery_receipt');assert.equal(draft.publication.delivery_verified,false);assert.equal(draft.publication.x_url,null);
  state.publications[1].result_json=state.publications[0].result_json;
  draft=(await service.findDrafts({},P)).drafts[0];assert.equal(draft.publication.status,'published');assert.equal(draft.publication.delivery_verified,true);assert.equal(draft.publication.x_url,'https://x.com/123456/status/123456789');
  const lookups=state.calls.filter(c=>c.q.includes('FROM studio_publications'));
  assert.equal(lookups.length,3);assert.ok(lookups.every(c=>c.q.includes('LEFT JOIN LATERAL')&&c.q.includes('draft_id=d.id AND revision=d.current_revision')));
});

test('unknown publication result fields do not expose arbitrary content',async()=>{
  const {state,service}=await fixture({publication:true});state.publications.push({id:id('3',1),draft_id:state.drafts[0].id,revision:1,status:'unknown',payload_json:'{}',result_json:JSON.stringify({status:'private-provider-error-details',debug:'sensitive-fields',x_url:'https://bad.example/details'}),updated_at:'2026-10-25T00:50:00Z'});
  const publication=(await service.findDrafts({},P)).drafts[0].publication;
  assert.equal(publication.status,'unknown');assert.equal(publication.debug,undefined);assert.equal(publication.x_url,null);assert.equal(publication.delivery_verified,false);
});

test('publication-enabled lookup stays at one SELECT for fifty drafts including absent receipts',async()=>{
  const {state,service}=await fixture({count:50,publication:true});
  for(let i=0;i<25;i++)state.publications.push({id:id('3',i+1),draft_id:state.drafts[i].id,revision:1,status:'requested',payload_json:'{}',result_json:'{}',updated_at:'2026-10-25T00:50:00Z'});
  const result=await service.findDrafts({limit:20},P);assert.equal(result.window.scanned_count,50);
  assert.equal(state.calls.filter(c=>c.q.startsWith('SELECT')).length,1);
  assert.equal(state.calls.filter(c=>c.q.includes('FROM studio_publications')).length,1);
  assert.ok(state.calls.find(c=>c.q.startsWith('SELECT')).q.includes('LEFT JOIN LATERAL'));
  state.calls.length=0;
  const overview=await service.workbenchOverview({},P);assert.equal(overview.drafts.observed_count,50);
  assert.equal(state.calls.filter(c=>c.q.startsWith('SELECT')).length,2);
  assert.equal(state.calls.filter(c=>c.q.includes('FROM studio_publications')).length,1);
});

test('publication-disabled lists never reference the optional request table',async()=>{
  const {state,service}=await fixture({count:50});await service.findDrafts({},P);await service.workbenchOverview({},P);
  assert.equal(state.calls.filter(c=>c.q.startsWith('SELECT')).length,3);
  assert.ok(state.calls.every(c=>!c.q.includes('studio_publications')&&!c.q.includes('publication_row')));
});

test('manual draft search and overview use the saved current topic title and category',async()=>{
  const {state,service,selection}=await manualFixture();
  const found=await service.findDrafts({query:selection.title},P);assert.equal(found.drafts.length,1);
  assert.equal(found.drafts[0].title,selection.title);assert.equal(found.drafts[0].content_type,'hot_take');
  assert.equal(found.drafts[0].brief_title,'工具 1');assert.equal(found.drafts[0].brief_content_type,'manual_selection');
  assert.equal((await service.findDrafts({query:'工具 1'},P)).drafts.length,1);
  const overview=await service.workbenchOverview({},P);assert.equal(overview.drafts.items[0].title,selection.title);
  assert.equal(overview.drafts.items[0].content_type,'hot_take');
  assert.ok(state.calls.filter(c=>c.q.includes('selection_receipt')).every(c=>c.q.includes("kind IN ('create','revise')")&&c.q.includes("COALESCE(response_json::jsonb #>> '{draft,revision}',response_json::jsonb->>'revision')=d.current_revision::text")&&c.q.includes('ORDER BY created_at DESC,id LIMIT 1')));
});

test('manual source pack never substitutes an old topic receipt for the current revision',async()=>{
  const {state,service}=await manualFixture();state.drafts[0].current_revision=2;
  await assert.rejects(service.findDrafts({},P),e=>e.code==='manual_selection_receipt_missing');
  await assert.rejects(service.workbenchOverview({},P),e=>e.code==='manual_selection_receipt_missing');
});

test('manual source pack with missing, malformed or mismatched selection fails closed',async()=>{
  for(const issue of ['missing','malformed','wrong_draft','wrong_brief','unknown_source','score_injection','running']) {
    const {state,service,response}=await manualFixture();
    if(issue==='missing')state.operations=[];
    else if(issue==='malformed')state.operations[0].response_json='{broken';
    else if(issue==='running')state.operations[0].status='running';
    else {
      if(issue==='wrong_draft')response.draft.id=id('2',9);
      if(issue==='wrong_brief')response.draft.brief_id=id('1',9);
      if(issue==='unknown_source')response.selection.news_ids=['absent-source'];
      if(issue==='score_injection')response.selection.score=100;
      state.operations[0].response_json=JSON.stringify(response);
    }
    await assert.rejects(service.findDrafts({}, {...P,scopes:['studio:read','studio:write']}));
  }
});

test('current selection is picked by revision without exposing or searching an old title',async()=>{
  const {state,service,response}=await manualFixture();
  const old={...structuredClone(response),draft:{...response.draft,revision:0},selection:{...response.selection,title:'旧版不该匹配的标题'}};
  state.operations.unshift({...state.operations[0],response_json:JSON.stringify(old)});
  assert.equal((await service.findDrafts({query:response.selection.title},P)).drafts.length,1);
  assert.equal((await service.findDrafts({query:old.selection.title},P)).drafts.length,0);
  assert.equal(state.calls.filter(c=>c.q.startsWith('SELECT')).length,2);
});

test('top-level revision receipt still requires its exact draft and brief bindings',async()=>{
  const {state,service,response}=await manualFixture();
  const flat={draft_id:response.draft.id,brief_id:response.draft.brief_id,revision:1,selection:response.selection};
  state.operations[0].response_json=JSON.stringify(flat);
  assert.equal((await service.findDrafts({},P)).drafts[0].title,response.selection.title);
  delete flat.brief_id;state.operations[0].response_json=JSON.stringify(flat);
  await assert.rejects(service.findDrafts({},P),e=>e.code==='manual_selection_receipt_mismatch');
});

test('candidate lookup searches source text literally while keeping previews and window bounded',async()=>{
  const {state,service}=await fixture({count:55});
  const result=await service.listCandidates({query:'具体功能',limit:2},P);
  assert.equal(result.briefs.length,2);assert.equal(result.matched_in_window,50);assert.equal(result.total_matches,null);
  assert.equal(result.more_matches_in_window,true);assert.equal(result.window.has_older_candidates,true);
  assert.equal(result.window.scanned_count,50);assert.equal(result.model_api_calls,0);
  assert.equal(result.briefs[0].source_preview[0].publisher,'官方');assert.equal(result.briefs[0].source_preview[0].text,undefined);
  assert.equal((await service.listCandidates({query:"%' OR 1=1 --"},P)).briefs.length,0);
  assert.ok(state.calls.every(c=>!c.q.includes('OR 1=1')));assert.ok(state.modes.every(m=>m==='read only'));
});

test('candidate empty states distinguish missing new materials from a non-matching search',async()=>{
  const full=await fixture(),empty=await fixture({count:0});
  assert.equal((await full.service.listCandidates({query:'找不到'},P)).empty_reason,'no_match_in_recent_window');
  assert.equal((await empty.service.listCandidates({},P)).empty_reason,'no_fresh_materials');
  assert.equal((await full.service.listCandidates({},P)).empty_reason,null);
});

test('invalid candidate search cannot create a connection or start collection',async()=>{
  const {state,service}=await fixture();
  for(const input of [null,[],{query:23},{query:'password=private'},{query:'x'.repeat(201)},{limit:51},{url:'https://example.com'},{collect:true}])await assert.rejects(service.listCandidates(input,P));
  await assert.rejects(service.listCandidates({}, {...P,scopes:[]}));assert.equal(state.calls.length,0);
});
