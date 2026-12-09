/* Ephemeral RSA fixtures and fake services only: no Cloudflare account, token or database. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createStudioMCP, STUDIO_MCP_TOOLS, STUDIO_MANAGED_MCP_TOOLS } from '../studio-mcp.mjs';
import { studioManagedConfig, studioManagedVerifier, requireManagedCapability } from '../studio-mcp-managed-auth.mjs';
const NOW = Date.parse('2026-10-23T08:00:00Z');
const PAIR = await crypto.subtle.generateKey({ name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048, publicExponent: new Uint8Array([1,0,1]), hash: 'SHA-256' }, true, ['sign','verify']);
const PUBLIC = { ...await crypto.subtle.exportKey('jwk', PAIR.publicKey), kid: 'offline-managed-test', alg: 'RS256', use: 'sig' };
const ENV = { CONTENT_MCP_ENABLED: 'true', CONTENT_MCP_AUTH_MODE: 'cloudflare_managed_owner_app', CONTENT_MCP_OWNER_APP_POLICY_APPROVED: 'true',
  CONTENT_MCP_RESOURCE: 'https://mcp.example.org/mcp', CONSOLE_ORIGIN: 'https://console.example.org',
  CONTENT_MCP_ACCESS_ISSUER: 'https://owner-team.cloudflareaccess.com', CONTENT_MCP_MANAGED_OAUTH_ISSUER: 'https://owner-team.cloudflareaccess.com',
  CONTENT_MCP_ACCESS_AUD: 'a'.repeat(64), CONTENT_MCP_ORIGINAL_CONSOLE_AUD: 'b'.repeat(64),
  CONTENT_MCP_OWNER_SUB: 'owner-uuid', CONTENT_MCP_OWNER_EMAIL: 'owner@example.org' };
const ID = '48ebe117-850e-4d55-b1a0-88ab1699dfbb', OP = '25ee5979-0b31-4946-bfba-e33e16c47b30';
const SAVE = { operation_id: OP, brief_id: ID, draft_id: null, expected_revision: 0, text: '这是一条保留来源的私有草稿。', claims: [] };
const encode = value => Buffer.from(JSON.stringify(value)).toString('base64url');
async function token(claims = {}, header = {}) {
  const body = { iss: ENV.CONTENT_MCP_ACCESS_ISSUER, aud: [ENV.CONTENT_MCP_ACCESS_AUD], sub: ENV.CONTENT_MCP_OWNER_SUB,
    email: ENV.CONTENT_MCP_OWNER_EMAIL, type: 'app', iat: NOW/1000-10, exp: NOW/1000+590, ...claims };
  const input = encode({alg:'RS256',typ:'JWT',kid:PUBLIC.kid,...header}) + '.' + encode(body);
  return input + '.' + Buffer.from(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', PAIR.privateKey, new TextEncoder().encode(input))).toString('base64url');
}
function setup(options = {}) {
  const calls=[], fetches=[], saved=new Map(), serviceCreations=[]; let clock=NOW;
  const verifier=studioManagedVerifier(async (...args)=>{
    fetches.push(args);
    if(options.fetchFailure) throw new Error('private-network-credential-never-disclose');
    return options.keyResponse ? options.keyResponse() : Response.json({keys:[PUBLIC]});
  },()=>clock);
  const worker=createStudioMCP({verifyManaged:verifier,verify:async()=>{throw new Error('generic verifier must not run');},serviceFactory:async()=>{serviceCreations.push(true);return {
    workbenchOverview:async(...args)=>{calls.push(['overview',...args]);return {production:{posting_paused:null,budget:null}};},
    findDrafts:async(...args)=>{calls.push(['find',...args]);return {drafts:[]};},
    listCandidates:async(...args)=>{calls.push(['list',...args]);return {candidates:[{id:ID}]};},
    getBrief:async(...args)=>{calls.push(['brief',...args]);return {brief:{id:ID,sources:[]}};},
    saveDraft:async(args,p)=>{calls.push(['save',args,p]);if(!saved.has(args.operation_id))saved.set(args.operation_id,{draft:{id:ID,brief_id:args.brief_id,revision:1,status:'editing',text:args.text,claims:args.claims},operation_id:args.operation_id,...(args.selection?{selection:args.selection}:{})});if(options.saveFailure)throw new Error('unknown private SQL');return saved.get(args.operation_id);},
    getDraftStatus:async(...args)=>{calls.push(['status',...args]);return saved.values().next().value||{draft:{id:ID,revision:1,status:'editing'}};},
    getOperation:async(args,p)=>{calls.push(['operation',args,p]);return {operation:saved.has(args.operation_id)?{id:args.operation_id,kind:'create',status:'complete',response:saved.get(args.operation_id)}:null};},
  };}});
  return {worker,env:{...ENV,...options.env},calls,fetches,verifier,serviceCreations,setClock:v=>{clock=v;}};
}
function request(jwt, method='tools/list',params={},extra={}) {
  return new Request(extra.url||ENV.CONTENT_MCP_RESOURCE,{method:extra.method||'POST',headers:{Accept:'application/json, text/event-stream','Content-Type':'application/json',...(jwt?{'Cf-Access-Jwt-Assertion':jwt}:{}),...extra.headers},
    ...((extra.method||'POST')==='POST'?{body:extra.body??JSON.stringify({jsonrpc:'2.0',id:1,method,params})}:{})});
}
const rpc=(f,jwt,method,params,extra)=>f.worker.fetch(request(jwt,method,params,extra),f.env);
const call=(f,jwt,name,args={})=>rpc(f,jwt,'tools/call',{name,arguments:args});

test('managed mode remains off until all explicit switches are present',async()=>{
  for(const env of [{CONTENT_MCP_ENABLED:undefined},{CONTENT_MCP_ENABLED:'false'},{CONTENT_MCP_AUTH_MODE:'unknown'},{CONTENT_MCP_OWNER_APP_POLICY_APPROVED:undefined},{CONTENT_MCP_OWNER_APP_POLICY_APPROVED:'false'}]){
    const f=setup({env}),r=await rpc(f,await token());assert.equal(r.status,503);assert.equal(f.calls.length+f.fetches.length,0);
  }
});
test('managed config requires separate HTTPS host app audience fixed owner and official team',async()=>{
  const bad=[{CONTENT_MCP_RESOURCE:'http://mcp.example.org/mcp'},{CONTENT_MCP_RESOURCE:'https://127.0.0.1/mcp'},{CONTENT_MCP_RESOURCE:'https://mcp.internal/mcp'},
    {CONTENT_MCP_RESOURCE:'https://mcp.example.org/mcp?token=x'},{CONTENT_MCP_RESOURCE:'https://mcp.example.org/other'},{CONTENT_MCP_RESOURCE:'https://u:p@mcp.example.org/mcp'},
    {CONTENT_MCP_RESOURCE:'https://mcp.example.org:8443/mcp'},{CONSOLE_ORIGIN:'https://mcp.example.org'},{CONTENT_MCP_ACCESS_ISSUER:'https://evil.example.org'},
    {CONTENT_MCP_ACCESS_ISSUER:'https://owner-team.cloudflareaccess.com/'},{CONTENT_MCP_MANAGED_OAUTH_ISSUER:'https://evil.example.org'},
    {CONTENT_MCP_ACCESS_AUD:ENV.CONTENT_MCP_ORIGINAL_CONSOLE_AUD},{CONTENT_MCP_ORIGINAL_CONSOLE_AUD:''},{CONTENT_MCP_ACCESS_AUD:'wildcard'},
    {CONTENT_MCP_OWNER_SUB:''},{CONTENT_MCP_OWNER_SUB:'owner\nother'},{CONTENT_MCP_OWNER_EMAIL:''},{CONTENT_MCP_OWNER_EMAIL:'*'},{CONTENT_MCP_OWNER_EMAIL:'Owner@example.org'}];
  for(const env of bad){const f=setup({env}),r=await rpc(f,await token());assert.equal(r.status,503,JSON.stringify(env));assert.equal(f.calls.length+f.fetches.length,0);}
});
test('resource metadata declares no nonexistent studio scopes and no identity data',async()=>{
  const f=setup();
  for(const path of ['/.well-known/oauth-protected-resource','/.well-known/oauth-protected-resource/mcp']){
    const r=await f.worker.fetch(new Request('https://mcp.example.org'+path),f.env);assert.equal(r.status,200);const b=await r.json();
    assert.equal(b.resource,ENV.CONTENT_MCP_RESOURCE);assert.deepEqual(b.authorization_servers,[ENV.CONTENT_MCP_MANAGED_OAUTH_ISSUER]);assert(!Object.hasOwn(b,'scopes_supported'));
    for(const secret of [ENV.CONTENT_MCP_OWNER_EMAIL,ENV.CONTENT_MCP_OWNER_SUB,ENV.CONTENT_MCP_ACCESS_AUD])assert(!JSON.stringify(b).includes(secret));
    assert.match(r.headers.get('Cache-Control'),/no-store/);
  }
  assert.equal(f.calls.length+f.fetches.length,0);
});
test('runtime does not fabricate Access authorization server metadata or endpoints',async()=>{
  const f=setup();for(const path of ['/.well-known/oauth-authorization-server','/authorize','/token','/register']){
    const r=await f.worker.fetch(new Request('https://mcp.example.org'+path),f.env);assert.equal(r.status,404);
  }
});
test('missing origin assertion challenges without advertising unverified OAuth scopes',async()=>{
  const f=setup(),r=await rpc(f,null);assert.equal(r.status,401);assert.match(r.headers.get('WWW-Authenticate'),/resource_metadata="https:\/\/mcp.example.org\/\.well-known\/oauth-protected-resource\/mcp"/);
  assert(!r.headers.get('WWW-Authenticate').includes('scope='));assert.equal(f.calls.length+f.fetches.length,0);
});
test('bare cookies opaque-looking token identity headers or generic Bearer never authenticate',async()=>{
  for(const headers of [{Cookie:'CF_Authorization=offline-not-real'},{Authorization:'Bearer oauth:offline-not-real'},{'Cf-Access-Authenticated-User-Email':ENV.CONTENT_MCP_OWNER_EMAIL},{Authorization:'Bearer '+await token()}]){
    const f=setup(),r=await rpc(f,null,undefined,undefined,{headers});assert.equal(r.status,401);assert.equal(f.calls.length+f.fetches.length,0);
  }
});
test('owner app assertion permits six private tools and reports no provider scope proof',async()=>{
  const f=setup(),jwt=await token(),r=await rpc(f,jwt),b=await r.json();assert.equal(r.status,200);
  assert.deepEqual(b.result.tools.map(t=>t.name),['list_candidates','get_content_brief','save_draft_revision','get_draft_status','get_workbench_status','find_drafts']);
  for(const tool of b.result.tools){assert.deepEqual(tool.securitySchemes,[{type:'oauth2',scopes:[]}]);assert.deepEqual(tool._meta.securitySchemes,tool.securitySchemes);}
  const p=await f.verifier(request(jwt),studioManagedConfig(f.env));assert.equal(p.authorizationSource,'fixed_owner_app_policy');assert.equal(p.oauthScopesVerified,false);assert.equal(p.oauthClientVerified,false);
  assert.deepEqual(p.capabilities,['studio:read','studio:write']);assert(!Object.hasOwn(p,'scopes'));assert(Object.isFrozen(p));assert(Object.isFrozen(p.capabilities));
});
test('managed status uses verified owner capabilities and preserves production unknowns',async()=>{
  for(const approved of [undefined,'false','true']){
    const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true',CONTENT_MCP_OWNER_PUBLICATION_APPROVED:approved}});
    const data=(await (await call(f,await token(),'get_workbench_status')).json()).result.structuredContent;
    assert.equal(data.capabilities.save_drafts,true);
    assert.equal(data.capabilities.request_publication,approved==='true');
    assert.equal(data.publication.production_readiness,'unknown');assert.equal(data.production.posting_paused,null);
    assert.equal(f.calls[0][2].oauthScopesVerified,false);assert.equal(f.calls[0][2].authorizationSource,'fixed_owner_app_policy');
    assert(!JSON.stringify(data).includes(ENV.CONTENT_MCP_OWNER_EMAIL));
  }
});
test('managed descriptors never mutate original generic JWT scope declarations',()=>{
  assert.deepEqual(STUDIO_MCP_TOOLS.find(t=>t.name==='save_draft_revision').securitySchemes,[{type:'oauth2',scopes:['studio:read','studio:write']}]);
  assert.deepEqual(STUDIO_MANAGED_MCP_TOOLS.find(t=>t.name==='save_draft_revision').securitySchemes,[{type:'oauth2',scopes:[]}]);
});
test('managed draft lookup preserves exclusive identifiers before constructing the service',async()=>{
  const f=setup(),jwt=await token();
  for(const args of [{},{draft_id:ID,operation_id:OP},{draft_id:null},{operation_id:null},{draft_id:ID,operation_id:null},{draft_id:'invalid'}]){
    const result=await (await call(f,jwt,'get_draft_status',args)).json();assert.equal(result.error.code,-32602);
  }
  assert.equal(f.serviceCreations.length,0);assert.equal(f.calls.length,0);
  for(const args of [{draft_id:ID},{operation_id:OP}]){
    const result=await (await call(f,jwt,'get_draft_status',args)).json();assert.equal(result.error,undefined);
  }
  assert.deepEqual(f.calls.map(c=>c[0]),['status','operation']);assert.equal(f.serviceCreations.length,2);
});
test('managed public capability requires both explicit production and fixed owner approval switches',async()=>{
  for(const env of [{},{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'},{CONTENT_MCP_OWNER_PUBLICATION_APPROVED:'true'},
    {CONTENT_MANUAL_PUBLICATION_ENABLED:'true',CONTENT_MCP_OWNER_PUBLICATION_APPROVED:'false'}]){
    const f=setup({env}),jwt=await token({scope:'studio:read studio:publish'}),p=await f.verifier(request(jwt),studioManagedConfig(f.env));
    assert.deepEqual(p.capabilities,['studio:read','studio:write']);assert.throws(()=>requireManagedCapability(p,'studio:publish'));
    const listed=await (await rpc(f,jwt)).json();assert.equal(listed.result.tools.length,6);
  }
  const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true',CONTENT_MCP_OWNER_PUBLICATION_APPROVED:'true'}}),jwt=await token(),p=await f.verifier(request(jwt),studioManagedConfig(f.env));
  assert.deepEqual(p.capabilities,['studio:read','studio:write','studio:publish']);assert.equal(requireManagedCapability(p,'studio:publish'),undefined);assert.equal(p.oauthScopesVerified,false);assert.equal(p.oauthClientVerified,false);
  const listed=await (await rpc(f,jwt)).json();assert.equal(listed.result.tools.length,9);
  for(const tool of listed.result.tools){assert.deepEqual(tool.securitySchemes,[{type:'oauth2',scopes:[]}]);assert.deepEqual(tool._meta.securitySchemes,tool.securitySchemes);}
  const publish=listed.result.tools.find(t=>t.name==='confirm_manual_publication');assert.equal(publish.annotations.destructiveHint,true);assert.equal(publish.annotations.openWorldHint,true);
  assert.throws(()=>requireManagedCapability({capabilities:['studio:read','studio:write','studio:publish']},'studio:publish'));
});
test('same owner browser assertion is app-role access but never proof of OAuth delegation',async()=>{
  const f=setup(),jwt=await token(),p=await f.verifier(request(jwt,undefined,undefined,{headers:{Cookie:'offline-owner-session',Authorization:'Bearer oauth:arbitrary'}}),studioManagedConfig(f.env));
  assert.equal(p.oauthScopesVerified,false);assert.equal(p.oauthClientVerified,false);assert.equal(requireManagedCapability(p,'studio:write'),undefined);
});
test('app role never trusts caller-supplied scope strings to create more capabilities',async()=>{
  const f=setup(),jwt=await token({scope:'admin publish studio:write'}),p=await f.verifier(request(jwt),studioManagedConfig(f.env));assert.equal(p.oauthScopesVerified,false);
  assert.throws(()=>requireManagedCapability(p,'publish'));assert.throws(()=>requireManagedCapability({capabilities:['studio:write']},'studio:write'));
});
test('wrong app audience issuer owner service type and multi-audience assertions are denied before JWKS',async()=>{
  const bad=[{iss:'https://other-team.cloudflareaccess.com'},{aud:ENV.CONTENT_MCP_ORIGINAL_CONSOLE_AUD},{aud:[ENV.CONTENT_MCP_ACCESS_AUD,ENV.CONTENT_MCP_ORIGINAL_CONSOLE_AUD]},
    {aud:[]},{aud:null},{sub:'other'},{email:'other@example.org'},{email:null},{type:'service'},{type:undefined}];
  for(const claims of bad){const f=setup(),r=await rpc(f,await token(claims));assert.equal(r.status,401,JSON.stringify(claims));assert.equal(f.calls.length+f.fetches.length,0);}
});
test('single string app audience optional JWT typ and case-insensitive signed email are supported',async()=>{
  const f=setup(),r=await rpc(f,await token({aud:ENV.CONTENT_MCP_ACCESS_AUD,email:'OWNER@example.org'},{typ:undefined}));assert.equal(r.status,200);
});
test('expiry lifetime issued-at and not-before are bounded and typed',async()=>{
  for(const claims of [{exp:NOW/1000},{exp:NOW/1000+3600},{exp:'later'},{iat:NOW/1000+1},{iat:null},{iat:NOW/1000+600},{nbf:NOW/1000+1},{nbf:'now'},{nbf:NOW/1000+600}]){
    const f=setup(),r=await rpc(f,await token(claims));assert.equal(r.status,401);assert.equal(f.calls.length+f.fetches.length,0);
  }
});
test('private long grants require explicit bounded configuration and retain the one-hour default',async()=>{
  assert.equal(studioManagedConfig(ENV).assertionMaxSeconds,3600);
  for(const limit of [3600,'','0','3599','3601','2592001','2592000.0',' 2592000','02592000','Infinity',null]){
    const f=setup({env:{CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS:limit,CONTENT_MCP_LONG_GRANT_APPROVED:'true'}});
    assert.equal((await rpc(f,await token())).status,503);assert.equal(f.fetches.length+f.calls.length,0);
  }
  for(const approved of [undefined,'false','TRUE']){
    const f=setup({env:{CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS:'2592000',CONTENT_MCP_LONG_GRANT_APPROVED:approved}});
    assert.equal((await rpc(f,await token())).status,503);assert.equal(f.fetches.length+f.calls.length,0);
  }
  for(const seconds of [3600,86400,604800,1209600,2592000]){
    const env={CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS:String(seconds),CONTENT_MCP_LONG_GRANT_APPROVED:'true'},now=NOW/1000;
    const f=setup({env});assert.equal(studioManagedConfig(f.env).assertionMaxSeconds,seconds);
    assert.equal((await rpc(f,await token({iat:now-1,exp:now+seconds-1}))).status,200);
    const over=setup({env});assert.equal((await rpc(over,await token({iat:now-1,exp:now+seconds}))).status,401);
    assert.equal(over.fetches.length+over.calls.length,0);
  }
});
test('approved long grants reject expired future wrong-identity and forged assertions and cannot publish',async()=>{
  const env={CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS:'2592000',CONTENT_MCP_LONG_GRANT_APPROVED:'true'},now=NOW/1000;
  const long={iat:now-7200,exp:now+2592000-7200};
  for(const claims of [{exp:now},{iat:now+1},{nbf:now+1},{exp:String(now+100)},{iat:null},
    {sub:'another-owner'},{aud:ENV.CONTENT_MCP_ORIGINAL_CONSOLE_AUD},{iss:'https://other.cloudflareaccess.com'},{type:'service'}]){
    const f=setup({env});assert.equal((await rpc(f,await token({...long,...claims}))).status,401);assert.equal(f.calls.length,0);
  }
  const forged=setup({env}),jwt=await token(long);
  const parts=jwt.split('.');parts[2]='A'.repeat(parts[2].length);
  assert.equal((await rpc(forged,parts.join('.'))).status,401);assert.equal(forged.calls.length,0);assert.equal(forged.fetches.length,1);
  const f=setup({env}),p=await f.verifier(request(jwt),studioManagedConfig(f.env));
  assert.deepEqual(p.capabilities,['studio:read','studio:write']);assert.throws(()=>requireManagedCapability(p,'studio:publish'));
  for(const extra of [{},{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'},{CONTENT_MCP_OWNER_PUBLICATION_APPROVED:'true'}]){
    const privateOnly=setup({env:{...env,...extra}}),listed=await (await rpc(privateOnly,jwt)).json();assert.equal(listed.result.tools.length,6);
  }
  const publicMode=setup({env:{...env,CONTENT_MANUAL_PUBLICATION_ENABLED:'true',CONTENT_MCP_OWNER_PUBLICATION_APPROVED:'true'}});
  assert.equal((await rpc(publicMode,jwt)).status,503);assert.equal(publicMode.fetches.length+publicMode.calls.length,0);
});
test('long-grant expiry and replacement assertions are checked on every request without an auth session cache',async()=>{
  const f=setup({env:{CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS:'2592000',CONTENT_MCP_LONG_GRANT_APPROVED:'true'}}),now=NOW/1000;
  const old=await token({iat:now-2591999,exp:now+1});
  assert.equal((await call(f,old,'get_draft_status',{draft_id:ID})).status,200);
  f.setClock(NOW+1000);assert.equal((await call(f,old,'get_draft_status',{draft_id:ID})).status,401);
  f.setClock(NOW+3601000);const renewed=await token({iat:now+3601,exp:now+3601+2592000});
  assert.equal((await call(f,renewed,'get_draft_status',{draft_id:ID})).status,200);
  assert.equal(f.calls.length,2);
});
test('unsigned symmetric remote-key critical header confusion and malformed signatures denied',async()=>{
  for(const header of [{alg:'none'},{alg:'HS256'},{typ:'at+jwt'},{kid:''},{jku:'https://evil.example.org/key'},{jwk:PUBLIC},{x5u:'https://evil.example.org/cert'},{crit:[]},{b64:false}]){
    const f=setup(),r=await rpc(f,await token({},header));assert.equal(r.status,401);assert.equal(f.calls.length+f.fetches.length,0);
  }
  for(const jwt of ['bad',('a'.repeat(17000))+'.b.c',(await token()).slice(0,-20)+'AAAA']){const f=setup(),r=await rpc(f,jwt);assert.equal(r.status,401);assert.equal(f.calls.length,0);}
});
test('JWKS uses pinned URL time limit manual redirects bounded response and safe key operations',async()=>{
  const cases=[{fetchFailure:true},{keyResponse:()=>new Response(null,{status:302,headers:{Location:'https://evil.example.org'}})},
    {keyResponse:()=>new Response('bad',{headers:{'Content-Type':'text/html'}})},{keyResponse:()=>new Response('bad',{headers:{'Content-Type':'application/json'}})},
    {keyResponse:()=>new Response('x'.repeat(65537),{headers:{'Content-Type':'application/json'}})},
    {keyResponse:()=>Response.json({keys:[]})},{keyResponse:()=>Response.json({keys:Array(17).fill(PUBLIC)})},
    {keyResponse:()=>Response.json({keys:[PUBLIC,PUBLIC]})},{keyResponse:()=>Response.json({keys:[{...PUBLIC,d:'private'}]})},
    {keyResponse:()=>Response.json({keys:[{...PUBLIC,key_ops:['sign']}]})}];
  for(const options of cases){const f=setup(options),r=await rpc(f,await token());assert.equal(r.status,401);assert.equal(await r.text(),'{"error":"invalid_token"}');assert.equal(f.calls.length,0);
    const [url,opts]=f.fetches[0];assert.equal(url,ENV.CONTENT_MCP_ACCESS_ISSUER+'/cdn-cgi/access/certs');assert.equal(opts.redirect,'manual');assert(opts.signal instanceof AbortSignal);
  }
});
test('JWKS cache expires after five minutes and failures do not retry on the same request',async()=>{
  const f=setup(),jwt=await token();await rpc(f,jwt);await rpc(f,jwt);assert.equal(f.fetches.length,1);f.setClock(NOW+300001);await rpc(f,jwt);assert.equal(f.fetches.length,2);
  const failed=setup({fetchFailure:true});await rpc(failed,jwt);assert.equal(failed.fetches.length,1);
});
test('wrong Host Origin resource query and console host are denied before auth',async()=>{
  for(const extra of [{headers:{Origin:'https://evil.example.org'}},{headers:{Origin:'null'}},{headers:{Origin:'https://console.example.org'}},{headers:{Host:'evil.example.org'}},
    {url:ENV.CONTENT_MCP_RESOURCE+'?anything=1'},{url:'https://console.example.org/mcp'}]){
    const f=setup(),r=await rpc(f,await token(),undefined,undefined,extra);assert.equal(r.status,403);assert.equal(f.calls.length+f.fetches.length,0);
  }
});
test('explicit ChatGPT Origin and server-side no-Origin requests can use valid app identity',async()=>{
  for(const headers of [{},{Origin:'https://chatgpt.com'}]){const f=setup(),r=await rpc(f,await token(),undefined,undefined,{headers});assert.equal(r.status,200);assert(!r.headers.get('Access-Control-Allow-Origin'));}
});
test('JSON-only POST prevents GET and browser form writes',async()=>{
  const jwt=await token();for(const extra of [{method:'GET'},{method:'DELETE'},{headers:{'Content-Type':'text/plain'}},{headers:{'Content-Type':'application/x-www-form-urlencoded'}}]){
    const f=setup(),r=await rpc(f,jwt,'tools/call',{name:'save_draft_revision',arguments:SAVE},extra);assert([405,415].includes(r.status));assert.equal(f.calls.length,0);
  }
});
test('real signed identity reaches save and status without publishing or calling paid services',async()=>{
  const f=setup(),jwt=await token();for(const [name,args]of [['list_candidates',{}],['get_content_brief',{candidate_id:ID}],['save_draft_revision',SAVE],['get_draft_status',{draft_id:ID}],['get_draft_status',{operation_id:OP}]]){
    const r=await call(f,jwt,name,args);assert.equal(r.status,200);assert(!((await r.json()).result.isError));
  }
  const p=f.calls.find(c=>c[0]==='save')[2];assert.equal(p.sub,ENV.CONTENT_MCP_OWNER_SUB);assert.equal(p.authorizationSource,'fixed_owner_app_policy');assert.equal(p.oauthScopesVerified,false);assert.deepEqual(p.scopes,['studio:read','studio:write']);
  assert.deepEqual(f.calls.map(c=>c[0]),['list','brief','save','status','status','operation','status']);
});
test('unknown managed write verifies original operation without retrying the save',async()=>{
  const f=setup({saveFailure:true}),jwt=await token(),r=await call(f,jwt,'save_draft_revision',SAVE),b=await r.json();
  assert.notEqual(b.result.isError,true);assert.equal(b.result.structuredContent.verification.status,'verified');
  assert.deepEqual(f.calls.map(c=>c[0]),['save','operation','status']);
  const receipt=await call(f,jwt,'get_draft_status',{operation_id:OP});assert.equal((await receipt.json()).result.structuredContent.draft.revision,1);assert.equal(f.calls.filter(c=>c[0]==='save').length,1);
});
test('extra fields and all audit publish budget shell tools remain unavailable',async()=>{
  const f=setup(),jwt=await token();for(const name of ['request_review','publish','post_comment','change_budget','run_shell']){const r=await call(f,jwt,name);assert.equal((await r.json()).error.code,-32602);}
  for(const extra of [{producer:'console'},{approved:true},{scopes:['admin']},{authorizationSource:'fixed_owner_app_policy'}]){const r=await call(f,jwt,'save_draft_revision',{...SAVE,...extra});assert.equal((await r.json()).error.code,-32602);}
  assert.equal(f.calls.length,0);
});
test('managed transport preserves handshake notification body limits and protocol constraints',async()=>{
  const f=setup(),jwt=await token(),r=await rpc(f,jwt,'initialize',{protocolVersion:'2025-11-25',capabilities:{},clientInfo:{name:'offline-test',version:'1'}});assert.equal((await r.json()).result.protocolVersion,'2025-11-25');
  const notification=await rpc(f,jwt,undefined,undefined,{body:JSON.stringify({jsonrpc:'2.0',method:'notifications/initialized'})});assert.equal(notification.status,202);
  assert.equal((await rpc(f,jwt,undefined,undefined,{body:'x'.repeat(131073)})).status,413);
  assert.equal((await rpc(f,jwt,undefined,undefined,{headers:{Accept:'application/json'}})).status,406);
  assert.equal(f.calls.length,0);
});
test('managed deployment template stays independent disabled and credential-free',async()=>{
  const source=await readFile(new URL('../wrangler.studio-managed.example.jsonc',import.meta.url),'utf8');
  assert.match(source,/"CONTENT_MCP_ENABLED": "false"/);assert.match(source,/"CONTENT_MCP_OWNER_APP_POLICY_APPROVED": "false"/);assert.match(source,/"CONTENT_MCP_AUTH_MODE": "cloudflare_managed_owner_app"/);
  assert.match(source,/"preview_urls": false/);assert.match(source,/REPLACE_WITH_NEW_MCP_ONLY/);assert(!source.includes('OPENAI_API_KEY'));assert(!source.includes('BUFFER_API_KEY'));
});
