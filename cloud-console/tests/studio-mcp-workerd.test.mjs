/* Real workerd execution, with only local fixture services and no credentials. */
import test,{before,after} from 'node:test';
import assert from 'node:assert/strict';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import {Miniflare,convertV4MiniflareOptions} from 'miniflare';
const ROOT=fileURLToPath(new URL('../',import.meta.url));
const RESOURCE='https://studio.example.org/mcp';
const BRIEF='48ebe117-850e-4d55-b1a0-88ab1699dfbb',OP='25ee5979-0b31-4946-bfba-e33e16c47b30';
const SAVE={operation_id:OP,brief_id:BRIEF,draft_id:null,expected_revision:0,text:'这是一条仅保存在离线夹具中的私有草稿。',claims:[{statement:'资料说明是离线测试',source_id:'source:offline',quote:'这段正文是本机离线测试资料，不是生产来源。'}],selection:{title:'本机离线选题',content_type:'tool_review',news_ids:['source:offline'],reason:'核验独立保存与读取，不产生公开操作'}};
let mf,worker;
before(async()=>{
 const bundled=await build({entryPoints:[fileURLToPath(new URL('./fixtures/studio-mcp-sdk-worker.mjs',import.meta.url))],absWorkingDir:ROOT,bundle:true,write:false,format:'esm',platform:'node',target:'es2022',logLevel:'silent'});
 assert.equal(bundled.outputFiles.length,1);
 // The pinned workerd supports dates only through 2026-10-13. Match the
 // existing offline Worker tests; do not rewrite any production config date.
 mf=new Miniflare(convertV4MiniflareOptions({workers:[{name:'studio-mcp-sdk-offline',modules:true,script:bundled.outputFiles[0].text,compatibilityDate:'2026-10-06',compatibilityFlags:['nodejs_compat'],bindings:{
  CONTENT_MCP_ENABLED:'true',CONTENT_MCP_RESOURCE:RESOURCE,CONTENT_MCP_ISSUER:'https://auth.example.org/',CONTENT_MCP_JWKS_URL:'https://auth.example.org/.well-known/jwks.json',CONTENT_MCP_AUDIENCE:RESOURCE,CONTENT_MCP_OWNER_SUB:'owner|offline',CONTENT_MCP_ALLOWED_ORIGINS:'https://chatgpt.com',CONTENT_MANUAL_PUBLICATION_ENABLED:'false',CONTENT_MCP_DIAGNOSTIC_ENABLED:'false',
 }}]}));
 await mf.ready;worker=await mf.getWorker('studio-mcp-sdk-offline');
});
after(async()=>{if(mf)await mf.dispose();});
async function state(){return (await worker.fetch('https://studio.example.org/__fixture/state')).json();}
async function rpc(method,params={},extra={}){
 // Use the real Worker service binding: dispatchFetch goes through a local HTTP
 // proxy whose Host is its loopback address, which correctly fails host pinning.
 const response=await worker.fetch(RESOURCE,{method:'POST',headers:{Host:'studio.example.org',Accept:'application/json, text/event-stream','Content-Type':'application/json','MCP-Protocol-Version':'2025-11-25',Authorization:'Bearer offline-owner',...extra.headers},body:extra.body??JSON.stringify({jsonrpc:'2.0',id:1,method,params})});
 const text=await response.text();return {response,value:text?JSON.parse(text):null};
}
test('workerd really rejects dynamic code generation',async()=>{
 const response=await worker.fetch('https://studio.example.org/__fixture/eval');assert.equal(response.status,200);assert.equal((await response.json()).dynamic_eval_blocked,true);
});
test('real Worker initializes and lists six SDK tools without opening a session or calling service',async()=>{
 const before=await state();const init=await rpc('initialize',{protocolVersion:'2025-11-25',capabilities:{},clientInfo:{name:'offline-sdk-client',version:'1'}});
 assert.equal(init.response.status,200,JSON.stringify({fixture:await state(),result:init.value}));assert.equal(init.value.result.protocolVersion,'2025-11-25');assert.equal(init.response.headers.get('mcp-session-id'),null);assert.equal(init.value.result.capabilities.tools.listChanged,false);
 const list=await rpc('tools/list');assert.equal(list.response.status,200);assert.deepEqual(list.value.result.tools.map(t=>t.name),['list_candidates','get_content_brief','save_draft_revision','get_draft_status','get_workbench_status','find_drafts']);assert.deepEqual((await state()).calls,before.calls);
});
test('repeated stateless requests with same RPC ID remain isolated and callable',async()=>{
 for(let i=0;i<3;i++){const result=await rpc('tools/call',{name:'list_candidates',arguments:{limit:1}});assert.equal(result.response.status,200);assert.equal(result.value.result.structuredContent.candidates[0].id,BRIEF);assert.equal(result.response.headers.get('mcp-session-id'),null);}
});
test('invalid arguments and read-only permission are rejected in Worker before service access',async()=>{
 const before=await state();const invalid=await rpc('tools/call',{name:'get_draft_status',arguments:{draft_id:BRIEF,operation_id:OP}});assert.equal(invalid.value.error.code,-32602);
 const denied=await rpc('tools/call',{name:'save_draft_revision',arguments:SAVE},{headers:{Authorization:'Bearer offline-reader'}});assert.equal(denied.response.status,403);assert.deepEqual((await state()).calls,before.calls);
 const absent=await rpc('tools/list',{}, {headers:{Authorization:''}});assert.equal(absent.response.status,401);
});
test('Worker performs one fixture save followed by independent exact readback and receipt lookup',async()=>{
 const before=await state();const saved=await rpc('tools/call',{name:'save_draft_revision',arguments:SAVE});assert.equal(saved.response.status,200);assert.equal(saved.value.result.structuredContent.verification.status,'verified');assert.equal(saved.value.result.structuredContent.draft.text,SAVE.text);assert.deepEqual(saved.value.result.structuredContent.selection,SAVE.selection);
 const middle=await state();assert.deepEqual(middle.calls.slice(before.calls.length),['save','status']);assert.equal(middle.stored_operations,1);
 const read=await rpc('tools/call',{name:'get_draft_status',arguments:{operation_id:OP}});assert.equal(read.value.result.structuredContent.operation_id,OP);assert.equal(read.value.result.structuredContent.verification.status,'verified');assert.deepEqual((await state()).calls.slice(middle.calls.length),['operation','status']);
});
test('unavailable publication remains unavailable with zero model and public calls',async()=>{
 const before=await state();for(const name of ['confirm_manual_publication','publish','send_comment','set_budget']){const result=await rpc('tools/call',{name,arguments:{}});assert.equal(result.value.error.code,-32602);}
 const final=await state();assert.deepEqual(final.calls,before.calls);assert.equal(final.model_api_calls,0);assert.equal(final.publications,0);
});
