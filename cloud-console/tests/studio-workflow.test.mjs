/* Pure offline services. The write is called at most once per invocation. */
import test from 'node:test';
import assert from 'node:assert/strict';
import {saveAndRead,savedOperation} from '../studio-workflow.mjs';
const ID='48ebe117-850e-4d55-b1a0-88ab1699dfbb',OP='25ee5979-0b31-4946-bfba-e33e16c47b30';
const INPUT={operation_id:OP,brief_id:ID,draft_id:null,expected_revision:0,text:'有来源的自然表达。',
  claims:[{statement:'可核实的事实',source_id:'source:abc',quote:'来源中的真实原文证据'}],
  selection:{title:'工具限制',content_type:'tool_review',news_ids:['source:abc'],reason:'说明条件'}};
const OWNER={sub:'owner',scopes:['studio:read','studio:write'],producer:'chatgpt'};
function fixture(options={}){
  const calls=[],saved={operation_id:OP,draft:{id:ID,brief_id:ID,revision:1,text:INPUT.text,claims:INPUT.claims,status:'editing'},selection:INPUT.selection};
  const data=structuredClone(saved);Object.assign(data.draft,options.draft||{});if(options.selection!==undefined)data.selection=options.selection;
  const service={saveDraft:async(input,owner)=>{calls.push(['save',input,owner]);if(options.writeError)throw options.writeError;return options.receipt??saved;},
    getDraftStatus:async(input,owner)=>{calls.push(['read',input,owner]);if(options.readError)throw options.readError;return data;},
    getOperation:async(input,owner)=>{calls.push(['operation',input,owner]);if(options.operationError)throw options.operationError;
      return {operation:options.operation??{id:OP,kind:'create',status:'complete',response:saved}};}};
  return {service,calls,saved,data};
}
test('a normal save returns independently read exact text, claims, selection and version',async()=>{
  const f=fixture(),r=await saveAndRead(f.service,INPUT,OWNER);assert.equal(r.verification.status,'verified');assert.equal(r.draft.text,INPUT.text);
  assert.deepEqual(f.calls.map(c=>c[0]),['save','read']);assert.deepEqual(f.calls[1][1],{draft_id:ID});assert.equal(f.calls[1][2],OWNER);
  assert.match(r.next_action,/尚未审核、排期或发布/);
});
test('object key ordering does not invalidate equal claims or selection',async()=>{
  const f=fixture();f.data.selection={reason:INPUT.selection.reason,news_ids:['source:abc'],content_type:'tool_review',title:'工具限制'};
  f.data.draft.claims=[{quote:INPUT.claims[0].quote,source_id:'source:abc',statement:'可核实的事实'}];
  assert.equal((await saveAndRead(f.service,INPUT,OWNER)).verification.status,'verified');
});
test('old scored drafts without manual selection retain exact readback support',async()=>{
  const f=fixture(),input={...INPUT};delete input.selection;delete f.saved.selection;delete f.data.selection;
  assert.equal((await saveAndRead(f.service,input,OWNER)).verification.status,'verified');
});
test('unknown commit outcome performs one receipt lookup and no second write',async()=>{
  const f=fixture({writeError:new Error('private SQL authentication data')});
  const r=await saveAndRead(f.service,INPUT,OWNER);assert.equal(r.verification.status,'verified');
  assert.deepEqual(f.calls.map(c=>c[0]),['save','operation','read']);assert.deepEqual(f.calls[1][1],{operation_id:OP});
});
test('known validation or CAS failures never run receipt recovery',async()=>{
  for(const code of ['invalid_claims','revision_conflict','draft_locked','invalid_save_payload']){
    const error=Object.assign(new Error('private'),{code}),f=fixture({writeError:error});
    await assert.rejects(saveAndRead(f.service,INPUT,OWNER),e=>e===error);assert.deepEqual(f.calls.map(c=>c[0]),['save']);
  }
});
test('unknown operation missing/running/foreign/kind mismatch stays unconfirmed without writes',async()=>{
  for(const operation of [{},{id:OP,status:'running',kind:'create'},{id:ID,status:'complete',kind:'create'},
    {id:OP,status:'complete',kind:'submit'},{id:OP,status:'unknown',kind:'revise'}]){
    const f=fixture({writeError:new Error('unknown'),operation});
    await assert.rejects(saveAndRead(f.service,INPUT,OWNER),{code:'operation_unconfirmed'});assert.deepEqual(f.calls.map(c=>c[0]),['save','operation']);
  }
});
test('malformed receipts never imply save success',async()=>{
  for(const receipt of [{},{operation_id:ID,draft:{}},{operation_id:OP,draft:{id:ID,revision:1}},
    {operation_id:OP,draft:{id:ID,revision:0,text:INPUT.text,claims:[]}}]){
    const f=fixture({receipt});await assert.rejects(saveAndRead(f.service,INPUT,OWNER),{code:'save_result_unknown'});assert.deepEqual(f.calls.map(c=>c[0]),['save']);
  }
});
test('readback changed content, current revision, claims, brief or selection is never verified',async()=>{
  for(const draft of [{id:OP},{revision:2},{text:'另一版'},{claims:[]},{brief_id:OP}]){
    const f=fixture({draft});await assert.rejects(saveAndRead(f.service,INPUT,OWNER),{code:'save_readback_mismatch'});assert.equal(f.calls.length,2);
  }
  for(const selection of [{...INPUT.selection,title:'changed'},null]){
    const f=fixture({selection});await assert.rejects(saveAndRead(f.service,INPUT,OWNER),{code:'save_readback_mismatch'});
  }
});
test('readback failure does not repeat the write or claim publication',async()=>{
  const error=new Error('database temporarily unavailable'),f=fixture({readError:error});
  await assert.rejects(saveAndRead(f.service,INPUT,OWNER),e=>e===error);assert.deepEqual(f.calls.map(c=>c[0]),['save','read']);
});
test('operation-only query independently reads draft rather than treating receipt as readback',async()=>{
  const f=fixture(),r=await savedOperation(f.service,OP,OWNER);assert.equal(r.verification.status,'verified');assert.deepEqual(f.calls.map(c=>c[0]),['operation','read']);
});

test('revision of an existing draft cannot be confirmed using a different draft id',async()=>{
  const f=fixture(),input={...INPUT,draft_id:OP,expected_revision:1};f.saved.draft.revision=2;f.data.draft.revision=2;
  await assert.rejects(saveAndRead(f.service,input,OWNER),{code:'save_readback_mismatch'});
});
