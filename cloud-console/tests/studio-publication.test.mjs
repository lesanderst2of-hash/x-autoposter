/* Offline immutable request fixtures: no model, Buffer, X or database network. */
import test from 'node:test';
import assert from 'node:assert/strict';
import {publicationPreview,publicationTarget,createPublicationService} from '../studio-publication.mjs';
import {sha} from '../studio-service.mjs';
import {publicationReceipt} from '../studio-publication-receipt.mjs';
const NOW=Date.parse('2026-10-25T02:00:00Z'),ID='48ebe117-850e-4d55-b1a0-88ab1699dfbb',OP='25ee5979-0b31-4946-bfba-e33e16c47b30';
const ENV={CONTENT_MANUAL_PUBLICATION_ENABLED:'true',CONTENT_MANUAL_X_ACCOUNT_ID:'1646170595720302592',CONTENT_MANUAL_BUFFER_CHANNEL:'6acb523c778b240e2fd51855',HYPERDRIVE_CACHE_DISABLED:'true'};
const OWNER={sub:'owner',scopes:['studio:read','studio:publish'],producer:'chatgpt'};
function data(){return {draft:{id:ID,brief_id:ID,revision:1,status:'editing',approval_post_id:null,text:'先把使用条件看明白。',claims:[{statement:'说明使用条件',source_id:'source:a',quote:'这里是足够长的真实来源证据'}]},
  brief:{id:ID,selection_mode:'manual_chat',expired:false,expires_at:new Date(NOW+3600000).toISOString(),source_digest:'d'.repeat(64),policy_hash:'a'.repeat(64),sources:[{id:'source:a',url:'https://example.org/official',primary_source:true,trust:.9}]},
  selection:{title:'工具使用条件',content_type:'tool_review',news_ids:['source:a'],reason:'补足讨论的条件'}};}
function fixture(options={}){
  const value=data(),queries=[],rows=new Map();let connections=0,reads=0;
  Object.assign(value.draft,options.draft||{});Object.assign(value.brief,options.brief||{});
  const tx=async(strings,...args)=>{const sql=strings.join('?');queries.push([sql,args]);
    if(sql.includes('pg_try_advisory'))return [{acquired:options.lock!==false}];
    if(sql.startsWith('SELECT * FROM studio_publications'))return rows.has(args[0])?[rows.get(args[0])]:[];
    if(sql.startsWith('SELECT current_revision,status'))return [{current_revision:value.draft.revision,status:value.draft.status}];
    if(sql.startsWith('SELECT id FROM studio_publications'))return [...rows.values()].filter(r=>r.draft_id===args[0]&&r.revision===args[1]).map(r=>({id:r.id}));
    if(sql.startsWith('INSERT INTO studio_publications')){const [id,draft_id,revision,request_hash,preview_hash,payload_json,owner_sub,created_at,expires_at,updated_at]=args;
      rows.set(id,{id,draft_id,revision,request_hash,preview_hash,payload_json,owner_sub,status:'requested',created_at,expires_at,result_json:'{}',updated_at});return [];}
    if(sql.startsWith('SET LOCAL '))return [];
    throw new Error('Unexpected test query: '+sql);
  };
  const sql={begin:async(mode,fn)=>{queries.push([mode]);return fn(tx);},end:async()=>{}};
  const studio={getDraftStatus:async()=>{reads++;if(options.readFailure)throw new Error('private SQL');return structuredClone(value);}};
  const service=createPublicationService({...ENV,...options.env},{studio,connect:async()=>{connections++;return sql;},clock:()=>NOW});
  return {service,value,queries,rows,connections:()=>connections,reads:()=>reads};
}
const prepare=async f=>(await f.service.prepare({draft_id:ID},OWNER));
const confirmInput=preview=>({operation_id:OP,draft_id:ID,expected_revision:1,preview_hash:preview.preview_hash,confirm_until:preview.preview.confirm_until,text:preview.preview.text,account_id:ENV.CONTENT_MANUAL_X_ACCOUNT_ID,delivery_mode:preview.preview.delivery_mode});
test('manual publication remains disabled and unconfigured fail-closed',async()=>{
  for(const flag of [undefined,'false','TRUE','1'])assert.throws(()=>publicationTarget({...ENV,CONTENT_MANUAL_PUBLICATION_ENABLED:flag}),{code:'manual_publication_disabled'});
  for(const env of [{CONTENT_MANUAL_X_ACCOUNT_ID:''},{CONTENT_MANUAL_X_ACCOUNT_ID:'@other'},{CONTENT_MANUAL_BUFFER_CHANNEL:'wrong'}])assert.throws(()=>publicationTarget({...ENV,...env}),{code:'manual_publication_not_configured'});
});
test('private preview binds full final text, sources, exact version, account and ten minute expiry',async()=>{
  const f=fixture(),r=await prepare(f);assert.equal(r.preview.text,f.value.draft.text+'\nhttps://example.org/official');assert.equal(r.preview.revision,1);
  assert.equal(r.preview.target.account_id,ENV.CONTENT_MANUAL_X_ACCOUNT_ID);assert.equal(r.preview.confirm_until,new Date(NOW+600000).toISOString());
  assert.match(r.preview_hash,/^[a-f0-9]{64}$/);assert.equal(r.model_scores,null);assert.equal(r.api_calls,0);assert.equal(r.publication_status,'not_requested');assert.equal(f.connections(),0);
});
test('delivery mode is part of the immutable preview and cannot be changed at confirmation',async()=>{
  const f=fixture(),queued=await prepare(f),immediate=await f.service.prepare({draft_id:ID,delivery_mode:'publish_now'},OWNER);
  assert.equal(queued.preview.version,2);assert.equal(queued.preview.delivery_mode,'random_queue');
  assert.equal(immediate.preview.delivery_mode,'publish_now');assert.equal(immediate.delivery_label,'立即发布');
  assert.notEqual(queued.preview_hash,immediate.preview_hash);assert.match(immediate.warning,/静默时段/);
  await assert.rejects(f.service.confirm({...confirmInput(queued),delivery_mode:'publish_now'},OWNER),{code:'publication_preview_changed'});
  assert.equal(f.rows.size,0);
  const accepted=await f.service.confirm(confirmInput(immediate),OWNER);
  assert.equal(accepted.publication.delivery_mode,'publish_now');
  assert.equal((await f.service.status({operation_id:OP},OWNER)).publication.delivery_mode,'publish_now');
  assert.equal(JSON.parse(f.rows.get(OP).payload_json).delivery_mode,'publish_now');
  await assert.rejects(f.service.confirm({...confirmInput(immediate),delivery_mode:'random_queue'},OWNER),{code:'operation_conflict'});
});
test('unsupported delivery modes fail before reads or database access and new requests require mode',async()=>{
  for(const mode of ['immediate','',null,{},true]){
    const f=fixture();await assert.rejects(f.service.prepare({draft_id:ID,delivery_mode:mode},OWNER),{code:'invalid_delivery_mode'});
    assert.equal(f.connections()+f.reads(),0);
    await assert.rejects(f.service.confirm({...confirmInput({preview_hash:'a'.repeat(64),preview:{confirm_until:new Date(NOW+1000).toISOString(),text:'正文'}}),delivery_mode:mode},OWNER),{code:'invalid_delivery_mode'});
    assert.equal(f.connections(),0);
  }
  const f=fixture(),input=confirmInput(await prepare(f));delete input.delivery_mode;
  await assert.rejects(f.service.confirm(input,OWNER),{code:'invalid_delivery_mode'});assert.equal(f.rows.size,0);
});
test('version-one receipts remain readable and idempotent without upgrading their delivery mode',async()=>{
  const f=fixture(),preview=await prepare(f),payload={...preview.preview,version:1};delete payload.delivery_mode;
  const canonical=v=>JSON.stringify(v,(_,x)=>x&&typeof x==='object'&&!Array.isArray(x)?Object.fromEntries(Object.keys(x).sort().map(k=>[k,x[k]])):x);
  const input={...confirmInput(preview),preview_hash:await sha(canonical(payload))};delete input.delivery_mode;
  f.rows.set(OP,{id:OP,draft_id:ID,revision:1,request_hash:await sha(canonical(input)),preview_hash:input.preview_hash,payload_json:canonical(payload),owner_sub:OWNER.sub,status:'requested',created_at:new Date(NOW).toISOString(),expires_at:payload.confirm_until,result_json:'{}',updated_at:new Date(NOW).toISOString()});
  assert.equal((await f.service.status({operation_id:OP},OWNER)).publication.delivery_mode,'random_queue');
  assert.equal((await f.service.confirm(input,OWNER)).publication.delivery_mode,'random_queue');
  assert.equal(f.queries.filter(q=>q[0].startsWith('INSERT')).length,0);
  await assert.rejects(f.service.confirm({...input,delivery_mode:'publish_now'},OWNER),{code:'operation_conflict'});
  f.rows.get(OP).payload_json=JSON.stringify({...payload,version:2,delivery_mode:'unrecognized'});
  assert.equal((await f.service.status({operation_id:OP},OWNER)).publication.delivery_mode,null);
});
test('preview refuses expired, malformed, non-manual, approved or versionless drafts',async()=>{
  for(const options of [{draft:{status:'approved'}},{draft:{approval_post_id:OP}},{draft:{revision:0}},{draft:{revision:'1'}},{draft:{brief_id:OP}},
    {draft:{text:''}},{brief:{selection_mode:'model'}},{brief:{expired:true}},{brief:{sources:null}}]){
    const f=fixture(options);await assert.rejects(prepare(f),{code:'manual_publication_ineligible'});assert.equal(f.connections(),0);
  }
  for(const expires_at of ['invalid',new Date(NOW-1).toISOString()])await assert.rejects(prepare(fixture({brief:{expires_at}})),{code:'confirmation_expired'});
});
test('preview requires selected sources and a finite unexpired confirmation bounded by source expiry',async()=>{
  const original=data(),until=new Date(NOW+600000).toISOString();
  for(const time of ['invalid',new Date(NOW).toISOString(),new Date(NOW+600001).toISOString()])await assert.rejects(publicationPreview(original,ENV,time,NOW),{code:'confirmation_expired'});
  const short=data();short.brief.expires_at=new Date(NOW+10000).toISOString();await assert.rejects(publicationPreview(short,ENV,until,NOW),{code:'confirmation_expired'});
  const none=data();none.draft.claims=[];await assert.rejects(publicationPreview(none,ENV,until,NOW),{code:'invalid_claims'});
  const wrong=data();wrong.selection.news_ids=[];await assert.rejects(publicationPreview(wrong,ENV,until,NOW),{code:'invalid_claims'});
});
test('read/write private scope does not imply independently authorized publication',async()=>{
  for(const scopes of [[],['studio:read'],['studio:write'],['studio:read','studio:write'],['studio:publish']]){
    const f=fixture();await assert.rejects(f.service.prepare({draft_id:ID},{...OWNER,scopes}),{code:'publication_scope_required'});assert.equal(f.connections()+f.reads(),0);
  }
});
test('confirmation inserts one owner-bound request and never claims scheduled or published',async()=>{
  const f=fixture(),preview=await prepare(f),input=confirmInput(preview),r=await f.service.confirm(input,OWNER);
  assert.equal(r.publication.status,'requested');assert.equal(r.publication.published,false);assert.equal(r.publication.model_scores,null);assert.equal(r.publication.api_calls,0);
  assert.equal(f.rows.size,1);assert.match(r.next_action,/不是发布成功/);
  const stored=f.rows.get(OP);assert.equal(stored.owner_sub,OWNER.sub);assert.deepEqual(JSON.parse(stored.payload_json),preview.preview);
  assert(f.queries.some(q=>q[0]==='SET LOCAL ROLE xstudio_publication_requester'));
  assert(!f.queries.some(q=>/DELETE|DROP|xautoposter|posts|studio_editor|BYPASSRLS/.test(q[0])));
});
test('same confirmation is idempotent; operation id reuse for changed content or owner conflicts',async()=>{
  const f=fixture(),input=confirmInput(await prepare(f));await f.service.confirm(input,OWNER);await f.service.confirm(input,OWNER);
  assert.equal(f.rows.size,1);assert.equal(f.queries.filter(q=>q[0].startsWith('INSERT')).length,1);
  for(const [value,owner] of [[{...input,text:'different'},OWNER],[input,{...OWNER,sub:'other'}]])await assert.rejects(f.service.confirm(value,owner),{code:'operation_conflict'});
});
test('draft edits, wrong target, stale hash/text and expired confirmation fail before insert',async()=>{
  for(const change of [{expected_revision:2},{preview_hash:'0'.repeat(64)},{text:'unconfirmed edit'},{account_id:'12345'},{confirm_until:new Date(NOW-1).toISOString()}]){
    const f=fixture(),input=confirmInput(await prepare(f));await assert.rejects(f.service.confirm({...input,...change},OWNER));assert.equal(f.rows.size,0);
  }
  const f=fixture(),input=confirmInput(await prepare(f));f.value.draft.text='edited after preview';await assert.rejects(f.service.confirm(input,OWNER),{code:'publication_preview_changed'});assert.equal(f.rows.size,0);
});
test('duplicate version with a fresh operation id and concurrent lock refusal do not insert',async()=>{
  const f=fixture(),input=confirmInput(await prepare(f));await f.service.confirm(input,OWNER);
  await assert.rejects(f.service.confirm({...input,operation_id:ID},OWNER),{code:'publication_already_requested'});assert.equal(f.rows.size,1);
  const locked=fixture({lock:false});await assert.rejects(locked.service.confirm(confirmInput(await prepare(locked)),OWNER),{code:'workbench_busy'});assert.equal(locked.rows.size,0);
});
test('unknown confirmation does not repeat any insertion and status lookup is read only',async()=>{
  const f=fixture(),input=confirmInput(await prepare(f));await f.service.confirm(input,OWNER);
  const before=f.queries.filter(q=>q[0].startsWith('INSERT')).length,r=await f.service.status({operation_id:OP},OWNER);
  assert.equal(r.publication.published,false);assert.equal(f.queries.filter(q=>q[0].startsWith('INSERT')).length,before);assert.equal(f.queries.at(-2)[0].startsWith('SET LOCAL '),true);
  await assert.rejects(f.service.status({operation_id:OP},{...OWNER,sub:'other'}),{code:'operation_not_found'});
});
test('only a verified actual X receipt for the bound account/channel may be displayed as published',async()=>{
  const f=fixture();await f.service.confirm(confirmInput(await prepare(f)),OWNER);const row=f.rows.get(OP);
  const base={status:'published',delivery_verified:true,account_id:ENV.CONTENT_MANUAL_X_ACCOUNT_ID,channel_id:ENV.CONTENT_MANUAL_BUFFER_CHANNEL,x_url:'https://x.com/account_handle/status/2110114639845421317'};
  row.status='ready';row.result_json=JSON.stringify(base);assert.equal((await f.service.status({operation_id:OP},OWNER)).publication.published,true);
  row.status='requested';assert.equal((await f.service.status({operation_id:OP},OWNER)).publication.published,false);row.status='ready';
  for(const patch of [{status:'queued'},{delivery_verified:false},{account_id:'other'},{channel_id:'other'},{x_url:'https://evil.example/account/status/123'},
    {x_url:'https://x.com/account/status/123?token=private'},{x_url:'https://u:p@x.com/account/status/123'},{x_url:'http://x.com/account/status/123'},{x_url:null}]){
    row.result_json=JSON.stringify({...base,...patch});assert.equal((await f.service.status({operation_id:OP},OWNER)).publication.published,false);
  }
});
test('console and MCP share the same fail-closed X receipt normalization',()=>{
  const payload_json=JSON.stringify({target:{account_id:ENV.CONTENT_MANUAL_X_ACCOUNT_ID,channel_id:ENV.CONTENT_MANUAL_BUFFER_CHANNEL}});
  for(const result of [{status:'published'},{status:'published',delivery_verified:true,x_url:'https://x.com/other/status/123'}]){
    const checked=publicationReceipt({status:'ready',payload_json,result_json:JSON.stringify(result)});
    assert.equal(checked.published,false);assert.equal(checked.result.status,'awaiting_delivery_receipt');assert.equal(checked.result.x_url,null);
  }
  assert.equal(publicationReceipt({payload_json:'invalid',result_json:'invalid'}).result.status,'unknown');
});
