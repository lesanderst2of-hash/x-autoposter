import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createCentralConsole} from '../central-console.mjs';
import {CentralError} from '../central-service.mjs';
import {accessVerifier} from '../worker.mjs';
const ORIGIN='https://console.example.com',CSRF='a'.repeat(64),OWNER='owner@example.com',OP='30000000-0000-4000-8000-000000000001';
const ENV={CONSOLE_ORIGIN:ORIGIN,TEAM_DOMAIN:'https://example.cloudflareaccess.com',OWNER_EMAIL:OWNER,POLICY_AUD:'b'.repeat(32),CENTRAL_CONTROL_ENABLED:'true'};
function fixture(){const calls=[],baseCalls=[],authCalls=[];const s={snapshot:async p=>{calls.push(['snapshot',p]);return {state:'available'};},events:async(v,p)=>{calls.push(['events',v,p]);return {events:[]};},getOperation:async(v,p)=>{calls.push(['operation',v,p]);return {operation:null};},setControl:async(v,p)=>{calls.push(['control',v,p]);return {accepted:true,operation_id:v.operation_id};},enqueueDiagnostic:async(v,p)=>{calls.push(['diagnostic',v,p]);return {accepted:true,operation_id:v.operation_id};}};
  const app=createCentralConsole({base:{fetch:async r=>{baseCalls.push(r);return new Response('existing');}},authenticate:async r=>{authCalls.push(r);if(r.headers.get('Cf-Access-Jwt-Assertion')!=='test-owner')throw new CentralError('private-token',401);return {identity:{email:OWNER},csrf_token:CSRF};},centralServiceFactory:()=>s});return {app,calls,s,baseCalls,authCalls};}
const req=(path,method='GET',payload,headers={})=>new Request(ORIGIN+path,{method,headers:{'Cf-Access-Jwt-Assertion':'test-owner',...(method==='POST'?{Origin:ORIGIN,'X-CSRF-Token':CSRF,'Content-Type':'application/json'}:{}),...headers},...(payload===undefined?{}:{body:JSON.stringify(payload)})});
test('enabled home GET and HEAD authenticate before a private fixed central redirect',async()=>{
 const {app,calls,baseCalls,authCalls}=fixture();
 for(const path of ['/','/index.html'])for(const method of ['GET','HEAD']){
  const r=await app.fetch(req(path,method),ENV);
  assert.equal(r.status,302);assert.equal(r.headers.get('Location'),'/central');assert.equal(await r.text(),'');
  assert.match(r.headers.get('Cache-Control'),/no-store, private/);assert.equal(r.headers.get('Pragma'),'no-cache');
  assert.match(r.headers.get('Content-Security-Policy'),/frame-ancestors 'none'/);
  assert.equal(r.headers.get('X-Content-Type-Options'),'nosniff');assert.equal(r.headers.get('Referrer-Policy'),'no-referrer');
  assert.equal(r.headers.get('Strict-Transport-Security'),'max-age=31536000');assert.equal(r.headers.get('Access-Control-Allow-Origin'),null);
 }
 assert.equal(authCalls.length,4);assert.equal(baseCalls.length,0);assert.equal(calls.length,0);
});
test('home redirect cannot bypass missing or non-owner authentication',async()=>{
 const {app,calls,baseCalls}=fixture();
 for(const path of ['/','/index.html'])for(const method of ['GET','HEAD']){
  const r=await app.fetch(new Request(ORIGIN+path,{method}),ENV);
  assert.equal(r.status,401);assert.equal(r.headers.get('Location'),null);assert.match(r.headers.get('Cache-Control'),/no-store/);
  assert.doesNotMatch(await r.text(),/private-token/);
 }
 const other=createCentralConsole({base:{fetch:()=>assert.fail('owner failure must not delegate')},
  authenticate:async()=>({identity:{email:'other@example.com'},csrf_token:CSRF})});
 const r=await other.fetch(req('/'),ENV);assert.equal(r.status,403);assert.equal(r.headers.get('Location'),null);
 assert.equal(baseCalls.length,0);assert.equal(calls.length,0);
});
test('disabled home routes retain base handling and non-read methods never redirect',async()=>{
 const {app,calls,baseCalls,authCalls}=fixture();
 for(const flag of [undefined,'false',true])for(const path of ['/','/index.html']){
  const r=await app.fetch(req(path),{...ENV,CENTRAL_CONTROL_ENABLED:flag});assert.equal(r.status,200);
  assert.equal(await r.text(),'existing');assert.equal(r.headers.get('Location'),null);
 }
 for(const method of ['POST','PUT','DELETE','OPTIONS'])for(const path of ['/','/index.html']){
  const r=await app.fetch(req(path,method),ENV);assert.equal(await r.text(),'existing');assert.equal(r.headers.get('Location'),null);
 }
 assert.equal(baseCalls.length,14);assert.equal(authCalls.length,0);assert.equal(calls.length,0);
});
test('home destination is same-origin fixed and never takes query headers or legacy paths as authority',async()=>{
 const {app,calls,baseCalls}=fixture();
 const r=await app.fetch(req('/?next=https%3A%2F%2Fevil.example%2F&returnTo=%2Fstudio','GET',undefined,{Location:'https://evil.example'}),ENV);
 assert.equal(r.status,302);assert.equal(r.headers.get('Location'),'/central');assert.equal(new URL(r.headers.get('Location'),ORIGIN).origin,ORIGIN);
 const foreign=await app.fetch(new Request('https://evil.example/index.html',{headers:{'Cf-Access-Jwt-Assertion':'test-owner'}}),ENV);
 assert.equal(foreign.status,403);assert.equal(foreign.headers.get('Location'),null);
 for(const path of ['/api/overview','/studio','/index.html/','/index.htm','/centralish','/style.css']){
  const legacy=await app.fetch(req(path),ENV);assert.equal(await legacy.text(),'existing');assert.equal(legacy.headers.get('Location'),null);
 }
 assert.equal(baseCalls.length,6);assert.equal(calls.length,0);
});
test('central brand stays inside the central panel and retains five current workflow workspace tabs',async()=>{
 const html=await readFile(new URL('../assets/central.html',import.meta.url),'utf8');
 assert.match(html,/<a class="brand" href="\/central">/);assert.doesNotMatch(html,/href="(?:\/studio|\/#posts)"/);
 assert.deepEqual([...html.matchAll(/<button data-workspace="([a-z]+)"/g)].map(v=>v[1]),['overview','postbox','schedule','runtime','settings']);
});
test('central wrapper delegates every existing route',async()=>{const {app,calls}=fixture();assert.equal(await(await app.fetch(req('/api/studio'),ENV)).text(),'existing');assert.equal(calls.length,0);});
test('owner authentication precedes disabled state and asset loading',async()=>{const {app,calls}=fixture();for(const path of ['/api/central','/central','/central.js','/central.css']){const r=await app.fetch(new Request(ORIGIN+path),{...ENV,CENTRAL_CONTROL_ENABLED:'false'});assert.equal(r.status,401);assert.doesNotMatch(await r.text(),/private-token/);}assert.equal(calls.length,0);});
test('real Access verifier preserves missing and invalid identity status',async()=>{const app=createCentralConsole({base:{fetch:async()=>new Response('existing')},authenticate:accessVerifier(async()=>{throw Error('must not fetch');},Date.now,()=>{})});assert.equal((await app.fetch(new Request(ORIGIN+'/api/central'),ENV)).status,401);assert.equal((await app.fetch(req('/api/central'),ENV)).status,403);});
test('feature flag defaults closed without touching database or service',async()=>{const {app,calls}=fixture();const r=await app.fetch(req('/api/central'),{...ENV,CENTRAL_CONTROL_ENABLED:undefined});assert.equal(r.status,200);const v=await r.json();assert.equal(v.state,'disabled');assert.equal(v.control,null);assert.equal(v.capabilities.set_publication,false);assert.equal(calls.length,0);assert.equal((await app.fetch(req('/api/central/control','POST',{}),{...ENV,CENTRAL_CONTROL_ENABLED:'false'})).status,503);assert.equal(calls.length,0);});
test('owner asset and JSON replies are private and use restrictive same-origin policy',async()=>{const {app}=fixture();for(const path of ['/central','/api/central']){const r=await app.fetch(req(path),{...ENV,ASSETS:{fetch:async()=>new Response('asset', {headers:{'Access-Control-Allow-Origin':'*'}})}});assert.equal(r.status,200);assert.match(r.headers.get('Cache-Control'),/no-store/);assert.match(r.headers.get('Content-Security-Policy'),/script-src 'self'/);assert.match(r.headers.get('Content-Security-Policy'),/frame-ancestors 'none'/);assert.equal(r.headers.get('Access-Control-Allow-Origin'),null);}});
for(const headers of [{Origin:'https://evil.example'},{'X-CSRF-Token':'wrong'},{'Content-Type':'text/plain'},{'Sec-Fetch-Site':'cross-site'}])test('reject write proof '+JSON.stringify(headers),async()=>{const {app,calls}=fixture();assert.equal((await app.fetch(req('/api/central/control','POST',{operation_id:OP,expected_revision:1,paused:true},headers),ENV)).status,403);assert.equal(calls.length,0);});
test('accepted writes return 202 with server-supplied owner-only principal',async()=>{const {app,calls}=fixture();for(const path of ['control','diagnostic'])assert.equal((await app.fetch(req('/api/central/'+path,'POST',{operation_id:OP}),ENV)).status,202);assert.equal(calls[0][2].sub,OWNER);assert.deepEqual(calls[0][2].scopes,['central:read','central:write']);assert.equal(calls[0][2].producer,'console');});
test('unknown commit is sanitized and never retried by router',async()=>{const {app,s}=fixture();let calls=0;s.setControl=async()=>{calls++;throw Error('postgres://private:secret@host');};const r=await app.fetch(req('/api/central/control','POST',{operation_id:OP}),ENV);assert.equal(r.status,503);assert.doesNotMatch(await r.text(),/postgres|private:secret/);assert.equal(calls,1);});
test('event cursor and operation query accept only one exact parameter',async()=>{const {app,calls}=fixture();for(const path of ['/api/central/events?after=-1','/api/central/events?after=01','/api/central/events?after=0&after=0','/api/central/events?after=9007199254740992','/api/central/operation?id=a&extra=b','/api/central?extra=b'])assert.equal((await app.fetch(req(path),ENV)).status,400);assert.equal(calls.length,0);assert.equal((await app.fetch(req('/api/central/events?after=12'),ENV)).status,200);assert.deepEqual(calls[0][1],{after:12});});
test('overlarge, malformed and query-bearing writes fail before service',async()=>{const {app,calls}=fixture();assert.equal((await app.fetch(req('/api/central/control','POST',{x:'a'.repeat(8200)}),ENV)).status,413);const r=req('/api/central/control','POST');assert.equal((await app.fetch(new Request(r,{body:'{'}),ENV)).status,400);assert.equal((await app.fetch(req('/api/central/control?x=1','POST',{}),ENV)).status,403);assert.equal(calls.length,0);});

test('M2 bounded read routes use the authenticated owner and reject ambiguous pages',async()=>{const {app,s}=fixture();const got=[];s.workflow=async p=>{got.push(['workflow',p]);return{configuration:{}};};s.content=async(v,p)=>{got.push(['content',v,p]);return{items:[]};};s.detail=async(v,p)=>{got.push(['detail',v,p]);return{item:{}};};for(const path of ['/api/central/workflow','/api/central/content?kind=topics&after=topic_a&limit=20','/api/central/detail?kind=source&id=x%3A1'])assert.equal((await app.fetch(req(path),ENV)).status,200);assert.equal(got[1][1].limit,20);assert.equal(got[2][1].id,'x:1');assert.equal(got[2][2].sub,OWNER);for(const path of ['/api/central/workflow?extra=true','/api/central/content?kind=sources&limit=20&limit=30','/api/central/content?kind=sources&limit=0','/api/central/content?kind=sources&extra=true','/api/central/detail?kind=draft&id=a&id=b'])assert.equal((await app.fetch(req(path),ENV)).status,400);});
test('M2 config/task/switch/cancel share same owner CSRF and private response protection',async()=>{const{app,s}=fixture(),got=[];for(const name of ['setSwitch','setConfig','enqueueTask','cancelTask'])s[name]=async(v,p)=>{got.push([name,v,p]);return{operation_id:v.operation_id,accepted:true};};for(const path of ['switch','config','task','cancel']){const ok=await app.fetch(req('/api/central/'+path,'POST',{operation_id:OP}),ENV);assert.equal(ok.status,202);assert.match(ok.headers.get('cache-control'),/no-store/);assert.equal((await app.fetch(req('/api/central/'+path,'POST',{operation_id:OP},{'X-CSRF-Token':'evil'}),ENV)).status,403);}assert.equal(got.length,4);assert.ok(got.every(v=>v[2].producer==='console'&&v[2].sub===OWNER));});
test('M2 task bodies retain small limit while config has a separately bounded allowance',async()=>{const{app,s}=fixture();let called=0;s.setConfig=async()=>{called++;return{accepted:true};};const large={value:{style:'中'.repeat(3000)}};assert.equal((await app.fetch(req('/api/central/config','POST',large),ENV)).status,202);assert.equal(called,1);assert.equal((await app.fetch(req('/api/central/task','POST',large),ENV)).status,413);assert.equal((await app.fetch(req('/api/central/config','POST',{value:'a'.repeat(33000)}),ENV)).status,413);});
test('M7 browser encryption helper remains owner protected and never cached',async()=>{const {app}=fixture();assert.equal((await app.fetch(new Request(ORIGIN+'/central-credentials.js'),ENV)).status,401);const r=await app.fetch(req('/central-credentials.js'),ENV);assert.equal(r.status,200);assert.match(r.headers.get('Cache-Control'),/no-store/);assert.match(r.headers.get('Content-Type'),/javascript/);assert.match(await r.text(),/^export const encryptCredential=/);});
test('M7 dedicated mailbox uses authenticated actor, owner CSRF and fixed route',async()=>{const{app,s,calls}=fixture();s.credentials=async p=>{calls.push(['credentials',p]);return {enabled:false,public_key:null};};s.changeCredential=async(v,p)=>{calls.push(['changeCredential',v,p]);return {operation_id:v.operation_id,kind:'enqueue_task',accepted:true,task_id:OP};};const read=await app.fetch(req('/api/central/credentials'),ENV);assert.equal(read.status,200);assert.deepEqual(calls[0][1],{sub:OWNER,scopes:['central:read','central:write'],producer:'console'});const input={operation_id:OP,provider:'gemini',action:'revoke',envelope:null};assert.equal((await app.fetch(req('/api/central/credentials','POST',input,{'X-CSRF-Token':'bad'}),ENV)).status,403);assert.equal(calls.length,1);assert.equal((await app.fetch(req('/api/central/credentials','POST',input),ENV)).status,202);assert.equal(calls[1][0],'changeCredential');assert.deepEqual(calls[1][1],input);assert.equal(calls[1][2].sub,OWNER);assert.equal((await app.fetch(req('/api/central/credentials?actor=attacker'),ENV)).status,400);});
test('M7 failed mailbox writes sanitize internal ciphertext and never retry',async()=>{const{app,s}=fixture();let calls=0;s.changeCredential=async()=>{calls++;throw Error('private-envelope-ciphertext-and-secret');};const r=await app.fetch(req('/api/central/credentials','POST',{operation_id:OP}),ENV);assert.equal(r.status,503);assert.doesNotMatch(await r.text(),/private-envelope/);assert.equal(calls,1);});

test('O01 history routes remain owner-only, bounded, uncached and separate from configuration restore',async()=>{
 const {app,s}=fixture(),calls=[];
 s.configHistory=async(v,p)=>{calls.push(['history',v,p]);return {items:[],has_more:false,next_before_version:null};};
 s.configVersion=async(v,p)=>{calls.push(['version',v,p]);return {version:v.version,value:{}};};
 s.restoreConfig=async(v,p)=>{calls.push(['restore',v,p]);return {operation_id:v.operation_id,kind:'set_config',accepted:true,desired_version:5,status:'pending'};};
 for(const path of ['/api/central/config-history?limit=20&before_version=7','/api/central/config-version?version=3']){
  const r=await app.fetch(req(path),ENV);assert.equal(r.status,200);assert.match(r.headers.get('cache-control'),/no-store/);
  assert.equal((await app.fetch(new Request(ORIGIN+path),ENV)).status,401);
 }
 assert.deepEqual(calls[0][1],{limit:20,before_version:7});assert.deepEqual(calls[1][1],{version:3});
 const count=calls.length;
 for(const path of ['/api/central/config-history?before_version=0','/api/central/config-history?limit=20&limit=30','/api/central/config-history?extra=1','/api/central/config-version?version=1&version=2','/api/central/config-version?version=01'])assert.equal((await app.fetch(req(path),ENV)).status,400);
 assert.equal(calls.length,count);
 const input={operation_id:OP,expected_version:4,version:3};
 assert.equal((await app.fetch(req('/api/central/config-restore','POST',input,{'X-CSRF-Token':'wrong'}),ENV)).status,403);
 assert.equal((await app.fetch(req('/api/central/config-restore','POST',input),ENV)).status,202);
 assert.deepEqual(calls.at(-1),['restore',input,{sub:OWNER,scopes:['central:read','central:write'],producer:'console'}]);
 assert.equal((await app.fetch(req('/api/central/config-restore?retry=1','POST',input),ENV)).status,403);
});

test('Postbox read and durable task routes retain owner scope, CSRF and private response boundaries',async()=>{
 const {app,calls,s}=fixture();s.content=async(v,p)=>{calls.push(['content',v,p]);return {kind:v.kind,items:[]};};s.detail=async(v,p)=>{calls.push(['detail',v,p]);return {kind:v.kind,item:{id:v.id}};};s.enqueueTask=async(v,p)=>{calls.push(['task',v,p]);return {accepted:true,operation_id:v.operation_id};};
 for(const kind of ['sync_postbox','approve_postbox','reject_postbox']){const payload=kind==='sync_postbox'?{}:{post_id:OP,expected_revision:2},body={operation_id:OP,kind,payload,config_version:1,max_attempts:1};const before=calls.length;assert.equal((await app.fetch(req('/api/central/task','POST',body,{'X-CSRF-Token':'wrong'}),ENV)).status,403);assert.equal(calls.length,before);const response=await app.fetch(req('/api/central/task','POST',body),ENV);assert.equal(response.status,202);assert.match(response.headers.get('Cache-Control'),/no-store/);assert.deepEqual(calls.at(-1)[2],{producer:'console',sub:OWNER,scopes:['central:read','central:write']});assert.equal(calls.at(-1)[1].kind,kind);}
 assert.equal((await app.fetch(req('/api/central/content?kind=postbox&after=&limit=20'),ENV)).status,200);assert.equal(calls.at(-1)[1].kind,'postbox');assert.equal((await app.fetch(req('/api/central/detail?kind=postbox&id='+OP),ENV)).status,200);const before=calls.length;assert.equal((await app.fetch(new Request(ORIGIN+'/api/central/detail?kind=postbox&id='+OP),ENV)).status,401);assert.equal(calls.length,before);
});
