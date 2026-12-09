/* Offline business-layer contract. Services and signing keys are local fixtures. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { createStudioToolset, StudioToolInputError, STUDIO_MCP_TOOLS, STUDIO_MANAGED_MCP_TOOLS } from '../studio-mcp-tools.mjs';
import { StudioAuthError } from '../studio-mcp-auth.mjs';
import { studioManagedVerifier } from '../studio-mcp-managed-auth.mjs';
const BRIEF='48ebe117-850e-4d55-b1a0-88ab1699dfbb', DRAFT='49ebe117-850e-4d55-b1a0-88ab1699dfbb', OP='25ee5979-0b31-4946-bfba-e33e16c47b30';
const SELECTION={title:'真实资料选题',content_type:'tool_review',news_ids:['source:abc'],reason:'补充可核验的限制'};
const SAVE={operation_id:OP,brief_id:BRIEF,draft_id:null,expected_revision:0,text:'这是基于真实来源的草稿。',claims:[{statement:'具体事实',source_id:'source:abc',quote:'可核验的完整原文摘录'}],selection:SELECTION};
const PRINCIPAL={sub:'owner|fixture',scopes:['studio:read','studio:write']};
const PUBLISH={operation_id:OP,draft_id:DRAFT,expected_revision:1,preview_hash:'a'.repeat(64),confirm_until:'2026-10-26T06:00:00Z',text:'已向用户完整展示的最终全文。',account_id:'1646170595720302592',delivery_mode:'random_queue'};
function setup({env={},principal=PRINCIPAL,managed=false,saveFailure=null,serviceFailure=null,statusChange=null,publicationFailure=null}={}){
 const calls=[],creations=[];let saved;
 const record=(name,fn)=>async(args,owner)=>{calls.push([name,args,owner]);if(serviceFailure)throw serviceFailure;return fn(args,owner);};
 const service={
  listCandidates:record('list',args=>({candidates:[{id:BRIEF}],window:{limit:50},query:args.query})),
  getBrief:record('brief',()=>({brief:{id:BRIEF},draft:{id:DRAFT,text:SAVE.text,claims:SAVE.claims},selection:SELECTION,revisions:history()})),
  findDrafts:record('find',()=>({drafts:[{id:DRAFT,title:SELECTION.title}]})),
  workbenchOverview:record('overview',()=>({scope:'private_workbench_recent_window',production:{posting_paused:null,budget:null},model_api_calls:0})),
  saveDraft:record('save',args=>{saved={operation_id:args.operation_id,draft:{id:args.draft_id??DRAFT,brief_id:args.brief_id,revision:args.expected_revision+1,text:args.text,claims:args.claims},selection:args.selection};if(saveFailure)throw saveFailure;return saved;}),
  getDraftStatus:record('status',()=>{const value=saved??{draft:{id:DRAFT,brief_id:BRIEF,revision:1,text:SAVE.text,claims:SAVE.claims},selection:SELECTION};return statusChange?statusChange({...value,revisions:history()}):{...value,revisions:history()};}),
  getOperation:record('operation',args=>({operation:saved?{id:args.operation_id,kind:'create',status:'complete',response:saved}:null})),
  publication:{prepare:record('prepare',()=>({preview:{text:PUBLISH.text,target:{account_id:PUBLISH.account_id}},publication_status:'not_requested'})),confirm:record('confirm',()=>{if(publicationFailure)throw publicationFailure;return {publication:{status:'requested',published:false}};}),status:record('publication_status',()=>({publication:{status:'requested',published:false}}))},
 };
 const factory=async supplied=>{creations.push(supplied);return service;};
 const tools=createStudioToolset({env,principal,managed,serviceFactory:factory});
 return {tools,calls,creations,service};
}
function history(){return Array.from({length:35},(_,i)=>({revision:i+1,producer:'chatgpt',created_at:'2026-10-26T00:00:00Z',text:'历史正文不得进入模型上下文',claims:[{statement:'历史机密'}],extra:'private'}));}
const inputError=error=>error instanceof StudioToolInputError&&error.code===-32602&&!/private|credential|RAW/.test(error.message);
const authError=error=>error instanceof StudioAuthError&&error.status===403&&error.code==='insufficient_scope';
const NOW=Date.parse('2026-10-26T00:00:00Z');
const KEY=await crypto.subtle.generateKey({name:'RSASSA-PKCS1-v1_5',modulusLength:2048,publicExponent:new Uint8Array([1,0,1]),hash:'SHA-256'},true,['sign','verify']);
const PUBLIC={...await crypto.subtle.exportKey('jwk',KEY.publicKey),kid:'offline-fixture',alg:'RS256',use:'sig'};
async function managedPrincipal(publish=false){
 const settings={accessIssuer:'https://fixture.cloudflareaccess.com',audience:'a'.repeat(64),ownerSub:'owner|fixture',ownerEmail:'owner@example.org',jwks:'https://fixture.cloudflareaccess.com/cdn-cgi/access/certs',manualPublicationApproved:publish};
 const encode=value=>Buffer.from(JSON.stringify(value)).toString('base64url');
 const data=encode({alg:'RS256',typ:'JWT',kid:PUBLIC.kid})+'.'+encode({iss:settings.accessIssuer,aud:[settings.audience],type:'app',sub:settings.ownerSub,email:settings.ownerEmail,iat:NOW/1000-10,exp:NOW/1000+600});
 const signature=Buffer.from(await crypto.subtle.sign('RSASSA-PKCS1-v1_5',KEY.privateKey,new TextEncoder().encode(data))).toString('base64url');
 const verify=studioManagedVerifier(async()=>Response.json({keys:[PUBLIC]}),()=>NOW);
 return verify(new Request('https://studio.example.org/mcp',{headers:{'Cf-Access-Jwt-Assertion':data+'.'+signature}}),settings);
}

test('six original tools and managed descriptors retain names, parameters and narrow OAuth schemes',()=>{
 assert.deepEqual(STUDIO_MCP_TOOLS.map(t=>t.name),['list_candidates','get_content_brief','save_draft_revision','get_draft_status','get_workbench_status','find_drafts']);
 assert.deepEqual(STUDIO_MANAGED_MCP_TOOLS.map(t=>t.name),STUDIO_MCP_TOOLS.map(t=>t.name));
 for(let i=0;i<STUDIO_MCP_TOOLS.length;i++){
  const tool=STUDIO_MCP_TOOLS[i],managed=STUDIO_MANAGED_MCP_TOOLS[i];assert.deepEqual(tool.securitySchemes,tool._meta.securitySchemes);assert.deepEqual(managed.securitySchemes,[{type:'oauth2',scopes:[]}]);
  assert.deepEqual(managed.inputSchema,tool.inputSchema);assert.equal(tool.inputSchema.type,'object');assert.equal(tool.inputSchema.additionalProperties,false);
  for(const word of ['oneOf','anyOf','allOf'])assert.equal(Object.hasOwn(tool.inputSchema,word),false);
 }
});
test('constructing and reading a catalog performs no service construction or business operation',()=>{
 const f=setup();assert.equal(f.tools.tools.length,6);assert.equal(f.tools.canSave,true);assert.equal(f.tools.canPublish,false);assert.match(f.tools.instructions,/save_draft_revision/);assert.deepEqual(f.calls,[]);assert.deepEqual(f.creations,[]);
});
test('read-only JWT hides save and rejects direct write before constructing service',async()=>{
 const f=setup({principal:{sub:PRINCIPAL.sub,scopes:['studio:read']}});assert.equal(f.tools.tools.length,5);assert.equal(f.tools.canSave,false);assert(!f.tools.tools.some(t=>t.name==='save_draft_revision'));
 await assert.rejects(f.tools.invoke('save_draft_revision',SAVE),authError);assert.deepEqual(f.creations,[]);
});
test('missing read scope, malformed identity and forged managed principal are rejected',()=>{
 for(const principal of [null,{}, {sub:'owner',scopes:['studio:write']},{sub:'owner',scopes:'studio:read'}])assert.throws(()=>setup({principal}),authError);
 assert.throws(()=>setup({managed:true,principal:{sub:'owner',capabilities:['studio:read','studio:write']}}),authError);
});
test('publication tools require both exact enabled flag and authenticated publish authority',()=>{
 for(const [flag,scope,count] of [['true',['studio:read','studio:write'],6],['false',['studio:read','studio:write','studio:publish'],6],['TRUE',['studio:read','studio:write','studio:publish'],6],['true',['studio:read','studio:write','studio:publish'],9]]){
  const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:flag},principal:{sub:PRINCIPAL.sub,scopes:scope}});assert.equal(f.tools.tools.length,count);assert.equal(f.tools.canPublish,count===9);assert.deepEqual(f.creations,[]);
 }
});
test('verified managed authority retains empty OAuth scopes without inventing token claims',async()=>{
 const principal=await managedPrincipal();const f=setup({managed:true,principal});assert.equal(f.tools.tools.length,6);assert.equal(f.tools.canSave,true);
 for(const tool of f.tools.tools)assert.deepEqual(tool.securitySchemes,[{type:'oauth2',scopes:[]}]);
 await f.tools.invoke('list_candidates',{limit:3});const owner=f.calls[0][2];assert.deepEqual(owner.scopes,['studio:read','studio:write']);assert.equal(owner.authorizationSource,'fixed_owner_app_policy');assert.equal(owner.oauthScopesVerified,false);assert.equal(owner.producer,'chatgpt');
});
test('verified optional managed publication retains approved capability only',async()=>{
 const principal=await managedPrincipal(true);const f=setup({managed:true,principal,env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'}});assert.equal(f.tools.tools.length,9);assert.equal(f.tools.canPublish,true);
 for(const tool of f.tools.tools)assert.deepEqual(tool.securitySchemes,[{type:'oauth2',scopes:[]}]);
 await f.tools.invoke('prepare_manual_publication',{draft_id:DRAFT});assert.deepEqual(f.calls.map(c=>c[0]),['prepare']);
});
test('unknown names and malformed arguments are fixed RPC input errors without service access',async()=>{
 const f=setup();for(const name of ['fetch_url','publish','set_budget','send_comment',null,{}])await assert.rejects(f.tools.invoke(name,{}),inputError);
 for(const args of [null,[],false,'RAW',1,{limit:0},{limit:51},{limit:1.5},{query:'x'.repeat(201)},{url:'https://private.example.org'}])await assert.rejects(f.tools.invoke('list_candidates',args),inputError);
 assert.deepEqual(f.calls,[]);assert.deepEqual(f.creations,[]);
});
test('draft identifiers are exclusive and UUID-bounded before service access',async()=>{
 const f=setup();for(const args of [{},{draft_id:DRAFT,operation_id:OP},{draft_id:null},{draft_id:'invalid'},{operation_id:OP,extra:true}])await assert.rejects(f.tools.invoke('get_draft_status',args),inputError);assert.deepEqual(f.creations,[]);
});
test('create and revise CAS shape cannot bypass zero/new versus positive/existing rules',async()=>{
 const f=setup();for(const args of [{...SAVE,expected_revision:1},{...SAVE,draft_id:DRAFT,expected_revision:0},{...SAVE,expected_revision:10001},{...SAVE,text:''},{...SAVE,claims:[{statement:'x',source_id:'https://bad',quote:'x'}]},{...SAVE,selection:{...SELECTION,content_type:'advertisement'}},{...SAVE,confirm_publish:true}])await assert.rejects(f.tools.invoke('save_draft_revision',args),inputError);assert.deepEqual(f.creations,[]);
});
test('candidate, brief, find and overview dispatch preserve arguments and no writes',async()=>{
 const f=setup();await f.tools.invoke('list_candidates',{query:'工具',limit:3});await f.tools.invoke('get_content_brief',{candidate_id:BRIEF});await f.tools.invoke('find_drafts',{query:'草稿',status:'editing',limit:2});const result=await f.tools.invoke('get_workbench_status');
 assert.deepEqual(f.calls.map(c=>c[0]),['list','brief','find','overview']);assert.deepEqual(f.calls[0][1],{query:'工具',limit:3});assert.equal(result.structuredContent.model_api_calls,0);assert.equal(result.structuredContent.production.posting_paused,null);assert.equal(result.structuredContent.capabilities.change_budget,false);
});
test('save requires independent exact readback before reporting verified success',async()=>{
 const f=setup();const result=await f.tools.invoke('save_draft_revision',SAVE);assert.deepEqual(f.calls.map(c=>c[0]),['save','status']);assert.equal(result.structuredContent.verification.status,'verified');assert.equal(result.structuredContent.draft.text,SAVE.text);assert.deepEqual(result.structuredContent.draft.claims,SAVE.claims);assert.deepEqual(result.structuredContent.selection,SELECTION);assert.equal(result.structuredContent.operation_id,OP);assert(!result.isError);
});
test('saved operation lookup checks completed receipt and independent version readback',async()=>{
 const f=setup();await f.tools.invoke('save_draft_revision',SAVE);f.calls.length=0;const result=await f.tools.invoke('get_draft_status',{operation_id:OP});assert.deepEqual(f.calls.map(c=>c[0]),['operation','status']);assert.equal(result.structuredContent.verification.status,'verified');
});
test('readback mismatches fail closed and never leak historical bodies or report saved',async()=>{
 for(const change of [value=>({...value,draft:{...value.draft,text:'other'}}),value=>({...value,draft:{...value.draft,revision:99}}),value=>({...value,draft:{...value.draft,brief_id:DRAFT}}),value=>({...value,selection:{...SELECTION,reason:'different'}})]){
  const f=setup({statusChange:change});const result=await f.tools.invoke('save_draft_revision',SAVE);assert.equal(result.isError,true);assert.equal(result.structuredContent.code,'save_readback_mismatch');assert.equal(result.structuredContent.recovery.tool,'get_draft_status');assert.deepEqual(result.structuredContent.recovery.arguments,{operation_id:OP});assert(!JSON.stringify(result).includes('历史正文'));assert.equal(f.calls.filter(c=>c[0]==='save').length,1);
 }
});
test('unknown write outcome uses one original receipt lookup without second save',async()=>{
 const f=setup({saveFailure:new Error('RAW private credential')});const result=await f.tools.invoke('save_draft_revision',SAVE);assert.deepEqual(f.calls.map(c=>c[0]),['save','operation','status']);assert.equal(result.structuredContent.verification.status,'verified');assert.equal(f.calls.filter(c=>c[0]==='save').length,1);
});
test('missing original operation remains unconfirmed with no blind write retry',async()=>{
 const f=setup();const result=await f.tools.invoke('get_draft_status',{operation_id:OP});assert.equal(result.isError,true);assert.equal(result.structuredContent.code,'operation_unconfirmed');assert.deepEqual(result.structuredContent.recovery,{action:'lookup_original_operation',tool:'get_draft_status',arguments:{operation_id:OP},automatic_write_retry:false});assert.deepEqual(f.calls.map(c=>c[0]),['operation']);
});
test('history is at most thirty metadata rows while current text claims and selection stay intact',async()=>{
 const f=setup();for(const [name,args] of [['get_content_brief',{candidate_id:BRIEF}],['get_draft_status',{draft_id:DRAFT}],['save_draft_revision',SAVE]]){
  const result=await f.tools.invoke(name,args),data=result.structuredContent;assert.equal(data.revisions.length,30);assert.equal(data.revision_history.total_count,null);assert.equal(data.revision_history.mode,'metadata_only');assert.equal(data.draft.text,SAVE.text);assert.deepEqual(data.draft.claims,SAVE.claims);assert.deepEqual(data.selection,SELECTION);
  for(const row of data.revisions)assert.deepEqual(Object.keys(row),['revision','producer','created_at','text_length']);assert(!JSON.stringify(data.revisions).includes('历史正文'));
 }
});
test('read-only business errors are safe fixed codes with bounded recovery IDs',async()=>{
 for(const [code,tool,args] of [['brief_expired','list_candidates',{candidate_id:BRIEF}],['source_integrity_failed',null,{candidate_id:BRIEF}],['unknown_source','get_content_brief',{candidate_id:BRIEF}]]){
  const error=Object.assign(new Error('RAW-SECRET-URL'),{code});const f=setup({serviceFailure:error});const result=await f.tools.invoke('get_content_brief',args);assert.equal(result.isError,true);assert.equal(result.structuredContent.code,code);assert.equal(result.structuredContent.recovery.tool,tool);assert.equal(result.structuredContent.recovery.automatic_write_retry,false);assert(!JSON.stringify(result).includes('RAW'));
 }
});
test('unknown service error never discloses details and cannot invent a write retry',async()=>{
 const f=setup({serviceFailure:new Error('RAW password Bearer hidden')});const result=await f.tools.invoke('list_candidates');assert.equal(result.structuredContent.code,'service_unavailable');assert.deepEqual(result.structuredContent.recovery,{action:'stop_and_explain',tool:null,arguments:null,automatic_write_retry:false});assert(!JSON.stringify(result).includes('RAW'));
});
test('authentication errors from business service retain HTTP-auth semantics',async()=>{
 const error=new StudioAuthError(403,'insufficient_scope'),f=setup({serviceFailure:error});await assert.rejects(f.tools.invoke('list_candidates'),e=>e===error);
});
test('prepare and status never confirm publication or imply requested means published',async()=>{
 const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'},principal:{sub:PRINCIPAL.sub,scopes:['studio:read','studio:write','studio:publish']}});await f.tools.invoke('prepare_manual_publication',{draft_id:DRAFT});const result=await f.tools.invoke('get_manual_publication_status',{operation_id:OP});assert.deepEqual(f.calls.map(c=>c[0]),['prepare','publication_status']);assert.equal(result.structuredContent.publication.status,'requested');assert.equal(result.structuredContent.publication.published,false);
});
test('publication confirm preserves exact preview and only invokes approved service once',async()=>{
 const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'},principal:{sub:PRINCIPAL.sub,scopes:['studio:read','studio:write','studio:publish']}});await f.tools.invoke('confirm_manual_publication',PUBLISH);assert.deepEqual(f.calls.map(c=>c[0]),['confirm']);assert.deepEqual(f.calls[0][1],PUBLISH);
});
test('delivery choices are bounded before service creation and forwarded without mode substitution',async()=>{
 const options={env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'},principal:{sub:PRINCIPAL.sub,scopes:['studio:read','studio:publish']}};
 for(const mode of ['publish_now','random_queue']){
  const f=setup(options);await f.tools.invoke('prepare_manual_publication',{draft_id:DRAFT,delivery_mode:mode});
  await f.tools.invoke('confirm_manual_publication',{...PUBLISH,delivery_mode:mode});
  assert.equal(f.calls[0][1].delivery_mode,mode);assert.equal(f.calls[1][1].delivery_mode,mode);
 }
 for(const mode of ['immediate','',null,{},true]){
  const f=setup(options);await assert.rejects(f.tools.invoke('prepare_manual_publication',{draft_id:DRAFT,delivery_mode:mode}),inputError);
  await assert.rejects(f.tools.invoke('confirm_manual_publication',{...PUBLISH,delivery_mode:mode}),inputError);assert.equal(f.creations.length,0);
 }
 const f=setup(options),missing={...PUBLISH};delete missing.delivery_mode;
 await assert.rejects(f.tools.invoke('confirm_manual_publication',missing),inputError);assert.equal(f.creations.length,0);
});
test('unknown publication result directs original operation status and never confirms twice',async()=>{
 const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'},principal:{sub:PRINCIPAL.sub,scopes:['studio:read','studio:publish']},publicationFailure:new Error('RAW-Bearer-secret')});const result=await f.tools.invoke('confirm_manual_publication',PUBLISH);assert.equal(result.isError,true);assert.equal(result.structuredContent.code,'publication_result_unknown');assert.deepEqual(result.structuredContent.recovery,{action:'lookup_original_operation',tool:'get_manual_publication_status',arguments:{operation_id:OP},automatic_write_retry:false});assert.deepEqual(f.calls.map(c=>c[0]),['confirm']);assert(!JSON.stringify(result).includes('RAW'));
});
