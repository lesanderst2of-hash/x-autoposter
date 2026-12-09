import test from 'node:test';
import assert from 'node:assert/strict';
import {createConnectionDiagnostic} from '../studio-connection-diagnostic.mjs';
import {createStudioMCP} from '../studio-mcp.mjs';
import {studioManagedVerifier, studioManagedConfig} from '../studio-mcp-managed-auth.mjs';
const NOW=Date.now(),START=new Date(NOW-1000).toISOString().replace(/\.\d{3}Z$/,'Z'),END=new Date(NOW+60000).toISOString().replace(/\.\d{3}Z$/,'Z');
const OPTIONS={CONTENT_MCP_DIAGNOSTIC_ENABLED:'true',DIAGNOSTIC_START_UTC:START,DIAGNOSTIC_END_UTC:END};
function harness(extra={}) {
  const events=[],pending=[]; let reads=0;
  const binding={record:async value=>{events.push(value);return {accepted:true,state:'active'};},read:async()=>{reads++;return {state:'active',accepted:0,counters:[],end:END};}};
  const env={...OPTIONS,MCP_DIAGNOSTIC:binding,...extra},ctx={waitUntil:p=>pending.push(p)};
  return {env,ctx,binding,events,pending,reads:()=>reads,flush:()=>Promise.all(pending)};
}
test('default, expired, invalid windows and missing context never transmit anything',async()=>{
  for(const [extra,context] of [[{CONTENT_MCP_DIAGNOSTIC_ENABLED:undefined},true],[{DIAGNOSTIC_END_UTC:START},true],[{DIAGNOSTIC_START_UTC:'2020-01-01T00:00:00Z',DIAGNOSTIC_END_UTC:'2020-01-01T00:01:00Z'},true],[{},false]]){
    const h=harness(extra),d=createConnectionDiagnostic(h.env,context?h.ctx:undefined,'POST','2025-11-25');
    d.record('initialize','ok');assert.notEqual((await d.read()).state,'active');await h.flush();assert.equal(h.events.length,0);assert.equal(h.reads(),0);
  }
});
test('only four finite classifiers cross binding, never raw method header payload identity or errors',async()=>{
  const h=harness(),d=createConnectionDiagnostic(h.env,h.ctx,'SECRET_METHOD','SECRET_PROTOCOL');
  d.record('initialize','ok');d.record('SECRET_STAGE','ok');d.record('auth','SECRET_STATUS');await h.flush();
  assert.deepEqual(h.events,[{stage:'initialize',status:'ok',method:'other',protocol:'other'}]);
  assert(!JSON.stringify(h.events).includes('SECRET'));
});
test('diagnostic rejection and synchronous exceptions cannot alter business response',async()=>{
  for(const fn of [()=>{throw Error('SECRET_ERROR');},async()=>{throw Error('SECRET_ERROR');}]){
    const h=harness();h.binding.record=fn;const d=createConnectionDiagnostic(h.env,h.ctx,'POST',null);d.record('initialize','ok');await h.flush();
  }
});
test('summary projects only finite counters and refuses polluted, oversized or inconsistent responses',async()=>{
  const h=harness(),d=createConnectionDiagnostic(h.env,h.ctx,'GET',null),counter={stage:'initialize',status:'ok',method:'post',protocol:'none',count:1};
  h.binding.read=async()=>({state:'active',accepted:1,end:END,counters:[counter],headers:'SECRET',identity:'SECRET'});
  const good=await d.read();assert.equal(good.accepted,1);assert(!JSON.stringify(good).includes('SECRET'));
  for(const value of [{state:'SECRET'},{state:'active',accepted:1,end:END,counters:[{...counter,headers:'SECRET'}]},{state:'active',accepted:2,end:END,counters:[counter]},{state:'active',accepted:65,end:END,counters:[counter]},{state:'active',accepted:1,end:END,counters:[{...counter,status:'SECRET'}]}]){
    h.binding.read=async()=>value;assert.equal((await d.read()).state,'unavailable');
  }
});
const ENV={CONTENT_MCP_ENABLED:'true',CONTENT_MCP_AUTH_MODE:'cloudflare_managed_owner_app',CONTENT_MCP_OWNER_APP_POLICY_APPROVED:'true',CONTENT_MCP_RESOURCE:'https://mcp.example.org/mcp',CONSOLE_ORIGIN:'https://console.example.org',CONTENT_MCP_ACCESS_ISSUER:'https://owner-team.cloudflareaccess.com',CONTENT_MCP_MANAGED_OAUTH_ISSUER:'https://owner-team.cloudflareaccess.com',CONTENT_MCP_ACCESS_AUD:'a'.repeat(64),CONTENT_MCP_ORIGINAL_CONSOLE_AUD:'b'.repeat(64),CONTENT_MCP_OWNER_SUB:'fixture-owner',CONTENT_MCP_OWNER_EMAIL:'owner@example.org'};
const PAIR=await crypto.subtle.generateKey({name:'RSASSA-PKCS1-v1_5',modulusLength:2048,publicExponent:new Uint8Array([1,0,1]),hash:'SHA-256'},true,['sign','verify']);
const PUBLIC={...await crypto.subtle.exportKey('jwk',PAIR.publicKey),kid:'fixture',alg:'RS256',use:'sig'};
const enc=value=>Buffer.from(JSON.stringify(value)).toString('base64url');
async function jwt(claims={}){const now=Math.floor(Date.now()/1000),input=enc({alg:'RS256',typ:'JWT',kid:'fixture'})+'.'+enc({iss:ENV.CONTENT_MCP_ACCESS_ISSUER,aud:[ENV.CONTENT_MCP_ACCESS_AUD],sub:ENV.CONTENT_MCP_OWNER_SUB,email:ENV.CONTENT_MCP_OWNER_EMAIL,type:'app',iat:now-1,exp:now+59,...claims});return input+'.'+Buffer.from(await crypto.subtle.sign('RSASSA-PKCS1-v1_5',PAIR.privateKey,new TextEncoder().encode(input))).toString('base64url');}
function worker(fetcher=async()=>Response.json({keys:[PUBLIC]}),clock=Date.now) {
  let services=0;const verifier=studioManagedVerifier(fetcher,clock);
  return {worker:createStudioMCP({verifyManaged:verifier,serviceFactory:async()=>{services++;throw Error('DATABASE_SECRET');}}),services:()=>services};
}
function request(path='/mcp',assertion,extra={}){return new Request('https://mcp.example.org'+path,{method:extra.method||'POST',headers:{Accept:'application/json, text/event-stream','Content-Type':'application/json',...(assertion?{'Cf-Access-Jwt-Assertion':assertion}:{}),...extra.headers},...((extra.method||'POST')==='POST'?{body:extra.body||JSON.stringify({jsonrpc:'2.0',id:1,method:'tools/list',params:{}})}:{})});}
test('real signed fixture records auth + tools list only, without DB, token claims or input content',async()=>{
  const h=harness(),w=worker(),token=await jwt();const r=await w.worker.fetch(request('/mcp',token),{...ENV,...h.env},h.ctx);
  assert.equal(r.status,200);assert.equal((await r.json()).result.tools.length,6);await h.flush();assert.equal(w.services(),0);
  assert(h.events.some(e=>e.stage==='tools_list'&&e.status==='ok'));assert(h.events.some(e=>e.stage==='auth'&&e.status==='ok'));
  for(const secret of [token,ENV.CONTENT_MCP_OWNER_SUB,ENV.CONTENT_MCP_OWNER_EMAIL,ENV.CONTENT_MCP_ACCESS_AUD,'Cf-Access-Jwt-Assertion'])assert(!JSON.stringify(h.events).includes(secret));
});
test('owner diagnostic read requires existing signed identity and origin, remains read-only, does not record itself',async()=>{
  const h=harness(),w=worker();
  const unauth=await w.worker.fetch(request('/connection-status',null,{method:'GET'}),{...ENV,...h.env},h.ctx);assert.equal(unauth.status,401);assert.equal(h.reads(),0);
  const foreign=await w.worker.fetch(request('/connection-status',await jwt(),{method:'GET',headers:{Origin:'https://evil.test'}}),{...ENV,...h.env},h.ctx);assert.equal(foreign.status,403);assert.equal(h.reads(),0);
  const good=await w.worker.fetch(request('/connection-status',await jwt(),{method:'GET'}),{...ENV,...h.env},h.ctx);assert.equal(good.status,200);assert.equal((await good.json()).state,'active');assert.equal(h.reads(),1);
  const post=await w.worker.fetch(request('/connection-status',await jwt()),{...ENV,...h.env},h.ctx);assert.equal(post.status,405);await h.flush();assert.equal(h.events.length,0);assert.equal(w.services(),0);
});
test('auth failures remain 401 with only fixed reason categories, no credential data',async()=>{
  for(const [claims,expected] of [[null,'auth_missing_assertion'],[{sub:'OTHER_OWNER_SECRET'},'auth_identity_rejected'],[{exp:1},'auth_expired']]){
    const h=harness(),w=worker(),r=await w.worker.fetch(request('/mcp',claims===null?null:await jwt(claims)),{...ENV,...h.env},h.ctx);assert.equal(r.status,401);await h.flush();assert(h.events.some(e=>e.status===expected));assert(!JSON.stringify(h.events).includes('SECRET'));assert.equal(w.services(),0);
  }
});
test('time rejection categories expose no values and keep every original condition closed',async()=>{
  const now=Math.floor(NOW/1000);
  const cases=[
    [{exp:undefined},'auth_exp_invalid'],[{exp:now+.5},'auth_exp_invalid'],
    [{exp:now},'auth_expired'],[{iat:undefined},'auth_iat_invalid'],
    [{iat:null},'auth_iat_invalid'],[{iat:now+1,exp:now+60},'auth_iat_future'],
    [{iat:now+60,exp:now+60},'auth_interval_rejected'],
    [{iat:now-3600,exp:now+1},'auth_lifetime_rejected'],
    [{nbf:null},'auth_nbf_invalid'],[{nbf:now+60,exp:now+60},'auth_nbf_invalid'],
    [{nbf:now+1,exp:now+60},'auth_nbf_future'],
  ];
  for(const [claims,expected] of cases){
    let fetches=0;const h=harness(),w=worker(async()=>{fetches++;return Response.json({keys:[PUBLIC]});},()=>NOW);
    const token=await jwt({iat:now-1,exp:now+60,...claims});
    const r=await w.worker.fetch(request('/mcp',token),{...ENV,...h.env},h.ctx);
    assert.equal(r.status,401);assert.equal((await r.json()).error,'invalid_token');await h.flush();
    assert(h.events.some(e=>e.stage==='auth'&&e.status===expected),expected);
    assert.equal(fetches,0);assert.equal(w.services(),0);
    for(const event of h.events)assert.deepEqual(Object.keys(event).sort(),['method','protocol','stage','status']);
    for(const secret of [token,ENV.CONTENT_MCP_OWNER_EMAIL,ENV.CONTENT_MCP_OWNER_SUB,String(now)])assert(!JSON.stringify(h.events).includes(secret));
  }
});
test('signed boundary fixtures retain the original time acceptance policy',async()=>{
  const now=Math.floor(NOW/1000),w=worker(undefined,()=>NOW);
  for(const claims of [{iat:now,exp:now+1},{iat:now-3599,exp:now+1},{iat:now-1,exp:now+1,nbf:now}]){
    const h=harness(),r=await w.worker.fetch(request('/mcp',await jwt(claims)),{...ENV,...h.env},h.ctx);
    assert.equal(r.status,200);assert.equal((await r.json()).result.tools.length,6);await h.flush();
    assert(h.events.some(e=>e.stage==='auth'&&e.status==='ok'));assert.equal(w.services(),0);
  }
});
test('failed JWKS and malformed assertions are fixed categories and keep authentication closed',async()=>{
  for(const [fetcher,token,expected] of [[async()=>{throw Error('NETWORK_SECRET');},await jwt(),'auth_jwks_unavailable'],[undefined,'SECRET_NOT_JWT','auth_format_rejected']]){
    const h=harness(),w=worker(fetcher),r=await w.worker.fetch(request('/mcp',token),{...ENV,...h.env},h.ctx);assert.equal(r.status,401);await h.flush();assert(h.events.some(e=>e.status===expected));assert(!JSON.stringify(h.events).includes('SECRET'));
  }
});
test('signature failure is a fixed category and never enables access',async()=>{
  const h=harness(),w=worker(),good=await jwt(),invalid=good.slice(0,-20)+'AAAAAAAAAAAAAAAAAAAA';
  const r=await w.worker.fetch(request('/mcp',invalid),{...ENV,...h.env},h.ctx);assert.equal(r.status,401);await h.flush();
  assert(h.events.some(e=>e.status==='auth_signature_rejected'));assert.equal(w.services(),0);assert(!JSON.stringify(h.events).includes(invalid));
});
test('legacy diagnostic labels do not change actual supported protocols or negotiation',async()=>{
  for(const protocol of ['2024-11-05','2024-10-07']){
    const h=harness(),w=worker(),token=await jwt();
    const blocked=await w.worker.fetch(request('/mcp',token,{headers:{'MCP-Protocol-Version':protocol}}),{...ENV,...h.env},h.ctx);assert.equal(blocked.status,400);
    const offered=await w.worker.fetch(request('/mcp',token,{body:JSON.stringify({jsonrpc:'2.0',id:1,method:'initialize',params:{protocolVersion:protocol,capabilities:{},clientInfo:{name:'fixture',version:'1'}}})}),{...ENV,...h.env},h.ctx);
    assert.equal((await offered.json()).result.protocolVersion,'2025-11-25');await h.flush();
    assert(h.events.some(e=>e.stage==='protocol'&&e.protocol===protocol&&e.status==='unsupported_protocol'));
    assert(h.events.some(e=>e.stage==='initialize'&&e.protocol===protocol&&e.status==='ok'));assert.equal(w.services(),0);
  }
});
test('protocol failures stay failures; a valid initialize has its own stage',async()=>{
  const cases=[{headers:{Accept:'application/json'},status:406,stage:'protocol'},{headers:{'Content-Type':'text/plain'},status:415,stage:'protocol'},{body:'SECRET_NOT_JSON',status:400,stage:'body'},{body:JSON.stringify({jsonrpc:'2.0',id:1,method:'initialize',params:{}}),status:200,stage:'initialize',kind:'invalid_parameters'},{body:JSON.stringify({jsonrpc:'2.0',id:1,method:'initialize',params:{protocolVersion:'2025-11-25',capabilities:{},clientInfo:{name:'SECRET_CLIENT',version:'1'}}}),status:200,stage:'initialize',kind:'ok'}];
  for(const c of cases){const h=harness(),w=worker(),r=await w.worker.fetch(request('/mcp',await jwt(),c),{...ENV,...h.env},h.ctx);assert.equal(r.status,c.status);await h.flush();assert(h.events.some(e=>e.stage===c.stage&&(!c.kind||e.status===c.kind)));assert(!JSON.stringify(h.events).includes('SECRET'));assert.equal(w.services(),0);}
});
