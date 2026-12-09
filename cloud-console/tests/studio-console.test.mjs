import test from 'node:test';
import assert from 'node:assert/strict';
import {createStudioConsole} from '../studio-console.mjs';
import {accessVerifier} from '../worker.mjs';
const ORIGIN='https://console.example.com',CSRF='a'.repeat(64),OWNER='owner@example.com';
const ENV={CONSOLE_ORIGIN:ORIGIN,TEAM_DOMAIN:'https://example.cloudflareaccess.com',OWNER_EMAIL:OWNER,POLICY_AUD:'b'.repeat(32),CONTENT_WORKBENCH_ENABLED:'true'};
function fixture(){const calls=[];const s={dashboard:async()=>({state:'ready',briefs:[],drafts:[]}),saveDraft:async(v,p)=>{calls.push([v,p]);return {operation_id:v.operation_id};},requestReview:async(v,p)=>{calls.push([v,p]);return {draft:{status:'queued'}};},getOperation:async v=>({operation:null})};
const app=createStudioConsole({base:{fetch:async()=>new Response('existing')},authenticate:async r=>{if(r.headers.get('Cf-Access-Jwt-Assertion')!=='test-owner')throw Error('private token');return {identity:{email:OWNER},csrf_token:CSRF};},serviceFactory:()=>s});return {app,calls,s};}
const req=(path,method='GET',payload,headers={})=>new Request(ORIGIN+path,{method,headers:{'Cf-Access-Jwt-Assertion':'test-owner',...(method==='POST'?{'Origin':ORIGIN,'X-CSRF-Token':CSRF,'Content-Type':'application/json'}:{}),...headers},...(payload?{body:JSON.stringify(payload)}:{})});
test('existing console routes unchanged',async()=>{const {app}=fixture();assert.equal(await(await app.fetch(req('/api/overview'),ENV)).text(),'existing');});
test('anonymous cannot read workspace even disabled',async()=>{const {app}=fixture();const r=await app.fetch(new Request(ORIGIN+'/api/studio'),{...ENV,CONTENT_WORKBENCH_ENABLED:'false'});assert.equal(r.status,503);assert.ok(!(await r.text()).includes('private token'));});
test('actual Access verifier preserves 401 and 403 for UI session expiry',async()=>{const app=createStudioConsole({base:{fetch:async()=>new Response('existing')},authenticate:accessVerifier(async()=>{throw Error('must not fetch');},Date.now,()=>{})});const missing=await app.fetch(new Request(ORIGIN+'/api/studio'),ENV);assert.equal(missing.status,401);const invalid=await app.fetch(req('/api/studio'),ENV);assert.equal(invalid.status,403);assert.equal((await invalid.json()).error,'owner_login_required');});
test('disabled page state has no database work',async()=>{const {app}=fixture();assert.equal((await(await app.fetch(req('/api/studio'),{...ENV,CONTENT_WORKBENCH_ENABLED:'false'})).json()).state,'disabled');});
test('private replies prohibit caching and external scripts',async()=>{const {app}=fixture();const r=await app.fetch(req('/api/studio'),ENV);assert.match(r.headers.get('Cache-Control'),/no-store/);assert.match(r.headers.get('Content-Security-Policy'),/script-src 'self'/);assert.equal(r.headers.get('Access-Control-Allow-Origin'),null);});
for(const headers of [{'Origin':'https://evil.example'},{'X-CSRF-Token':'wrong'},{'Content-Type':'text/plain'},{'Sec-Fetch-Site':'cross-site'}])test('reject cross-origin or bad write proof '+JSON.stringify(headers),async()=>{const {app,calls}=fixture();const r=await app.fetch(req('/api/studio/save','POST',{text:'x'},headers),ENV);assert.equal(r.status,403);assert.equal(calls.length,0);});
test('server supplies console producer and owner principal',async()=>{const {app,calls}=fixture();const r=await app.fetch(req('/api/studio/save','POST',{operation_id:'test'}),ENV);assert.equal(r.status,200);assert.equal(calls[0][1].producer,'console');assert.equal(calls[0][1].sub,OWNER);});
test('unknown service error yields no sensitive detail or automatic retry',async()=>{const {app,s}=fixture();let n=0;s.saveDraft=async()=>{n++;throw Error('postgres://private/secret');};const r=await app.fetch(req('/api/studio/save','POST',{text:'x'}),ENV);assert.equal(r.status,503);assert.ok(!(await r.text()).includes('postgres'));assert.equal(n,1);});
test('reject duplicate query keys',async()=>{const {app}=fixture();assert.equal((await app.fetch(req('/api/studio/operation?id=a&id=b'),ENV)).status,400);});
test('reject overlarge request before service invocation',async()=>{const {app,calls}=fixture();const r=await app.fetch(req('/api/studio/save','POST',{text:'a'.repeat(600001)}),ENV);assert.equal(r.status,413);assert.equal(calls.length,0);});

test('publication routes remain disabled without explicit configuration',async()=>{
  const {app}=fixture();for(const path of ['prepare','confirm'])assert.equal((await app.fetch(req('/api/studio/publication/'+path,'POST',{}),ENV)).status,403);
});
test('owner publication preview, confirmation and readback reuse the narrow service with CSRF',async()=>{
  const seen=[],s={dashboard:async()=>({state:'ready',briefs:[],drafts:[]})};
  const app=createStudioConsole({base:{fetch:async()=>new Response('base')},authenticate:async()=>({identity:{email:OWNER},csrf_token:CSRF}),serviceFactory:()=>s,publicationFactory:()=>Object.fromEntries(['prepare','confirm','status'].map(kind=>[kind,async(input,owner)=>{seen.push({kind,input,owner});return {kind};}]))});
  const env={...ENV,CONTENT_MANUAL_PUBLICATION_ENABLED:'true',CONTENT_MANUAL_X_ACCOUNT_ID:'12345',CONTENT_MANUAL_BUFFER_CHANNEL:'a'.repeat(24)};
  const data=await(await app.fetch(req('/api/studio'),env)).json();assert.equal(data.capabilities.manual_publication_enabled,true);
  assert.equal((await app.fetch(req('/api/studio/publication/confirm','POST',{delivery_mode:'publish_now'},{'X-CSRF-Token':'bad'}),env)).status,403);assert.equal(seen.length,0);
  for(const kind of ['prepare','confirm'])assert.equal((await app.fetch(req('/api/studio/publication/'+kind,'POST',{delivery_mode:'random_queue'}),env)).status,200);
  assert.equal((await app.fetch(req('/api/studio/publication/status?id=receipt'),env)).status,200);
  assert.deepEqual(seen.map(x=>x.kind),['prepare','confirm','status']);assert.equal(seen[1].owner.sub,OWNER);assert.ok(seen[1].owner.scopes.includes('studio:publish'));
});

test('console maps only its authenticated configured owner to the pinned MCP subject',async()=>{
  const seen=[],subject='11111111-1111-4111-8111-111111111111';const app=createStudioConsole({base:{fetch:async()=>new Response('base')},authenticate:async()=>({identity:{email:OWNER},csrf_token:CSRF}),serviceFactory:()=>({}),publicationFactory:()=>({status:async(input,p)=>{seen.push(p);return {publication:{id:input.operation_id}};}})});
  const env={...ENV,CONTENT_MANUAL_PUBLICATION_ENABLED:'true',CONTENT_MANUAL_X_ACCOUNT_ID:'12345',CONTENT_MANUAL_BUFFER_CHANNEL:'a'.repeat(24),CONTENT_MCP_OWNER_SUB:subject,CONTENT_MCP_OWNER_EMAIL:OWNER};
  assert.equal((await app.fetch(req('/api/studio/publication/status?id=test'),env)).status,200);assert.equal(seen[0].sub,subject);
  assert.equal((await app.fetch(req('/api/studio/publication/status?id=test'),{...env,CONTENT_MCP_OWNER_EMAIL:'someone@example.com'})).status,403);assert.equal(seen.length,1);
});
