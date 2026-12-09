import test from 'node:test';
import assert from 'node:assert/strict';
import {createCentralService,centralRequestHash} from '../central-service.mjs';
const NOW=Date.parse('2026-10-26T10:00:00.000Z'),OP='30000000-0000-4000-8000-000000000001',T='40000000-0000-4000-8000-000000000001';
const P={sub:'owner@example.com',scopes:['central:read','central:write'],producer:'console'},ENV={CENTRAL_CONTROL_ENABLED:'true',HYPERDRIVE_CACHE_DISABLED:'true',HYPERDRIVE:{connectionString:'test'}};
function fixture(){const state={control:{id:1,revision:1,desired_paused:1,updated_at:new Date(NOW).toISOString(),observed_revision:null,observed_paused:null,observed_at:null,event_seq:0},ops:[],tasks:[],events:[],modules:[],calls:[],modes:[],failCommit:false,ends:0};
  async function tx(strings,...v){const q=strings.join('?').replace(/\s+/g,' ').trim();state.calls.push({q,v});if(q.startsWith('SET LOCAL'))return [];
    if(q.startsWith('SELECT * FROM central_control'))return [{...state.control}];
    if(q.startsWith('SELECT id,kind,request_hash'))return state.ops.filter(o=>o.id===v[0]);
    if(q.startsWith('SELECT id,kind,status'))return state.tasks;
    if(q.startsWith('SELECT module,'))return state.modules;
    if(q.startsWith('SELECT seq,code,'))return state.events.filter(e=>e.seq>v[0]).slice(0,50);
    if(q.startsWith('UPDATE central_control SET revision=')){Object.assign(state.control,{revision:v[0],desired_paused:v[1],updated_at:v[2]});return [];}
    if(q.startsWith('UPDATE central_control SET event_seq=')){state.control.event_seq++;return [{event_seq:state.control.event_seq}];}
    if(q.startsWith('INSERT INTO central_audit'))return [];
    if(q.startsWith('INSERT INTO central_operations')){state.ops.push({id:v[0],kind:q.includes("'set_publication'")?'set_publication':'enqueue_diagnostic',request_hash:v[1],response_json:v[2],created_at:v[3]});return [];}
    if(q.startsWith('INSERT INTO central_events')){state.events.push(Object.fromEntries(['seq','code','target_id','revision','created_at'].map((k,i)=>[k,v[i]])));return [];}
    if(q.startsWith('INSERT INTO central_tasks')){state.tasks.push({id:v[0],kind:'diagnostic_snapshot',status:'queued',revision:v[1],attempt:0,created_at:v[2],updated_at:v[3],error_code:null,result_json:null,lease_token:'never-expose',lease_expires_at:'never-expose'});return [];}
    throw Error('unexpected SQL '+q);
  }
  const connect=async()=>({begin:async(mode,fn)=>{state.modes.push(mode);const value=await fn(tx);if(state.failCommit)throw Error('postgres://private');return value;},end:async()=>{state.ends++;}});
  return {state,connect,service:createCentralService(ENV,{connect,clock:()=>NOW})};}
test('snapshot keeps unobserved control unknown and unimplemented connectors unavailable',async()=>{const {state,service}=fixture();const v=await service.snapshot(P);assert.equal(v.control.state,'unknown');assert.equal(v.control.observed_paused,null);assert.equal(v.control.applied,false);assert.equal(v.remote_queue.verified,false);assert.equal(v.modules.find(m=>m.module==='tikhub_x').state,'unavailable');assert.equal(v.modules.find(m=>m.module==='publisher').state,'unknown');assert.equal(state.modes[0],'read only');assert.match(state.calls[0].q,/ROLE xcontrol_reader/);assert.ok(state.calls.every(c=>/^(SET LOCAL|SELECT)/.test(c.q)));});
test('freshness rejects stale and future provider observations',async()=>{for(const offset of [-90001,5001]){const {state,service}=fixture();Object.assign(state.control,{observed_revision:1,observed_paused:1,observed_at:new Date(NOW+offset).toISOString()});state.modules=[{module:'central_worker',observed_at:state.control.observed_at,status:'ok',error_code:null}];const v=await service.snapshot(P);assert.equal(v.control.state,'stale');assert.equal(v.control.applied,false);assert.equal(v.modules.find(m=>m.module==='central_worker').state,'stale');}});
test('only exact fresh observed revision proves central rule applied',async()=>{const {state,service}=fixture();Object.assign(state.control,{observed_revision:1,observed_paused:1,observed_at:new Date(NOW).toISOString()});assert.equal((await service.snapshot(P)).control.state,'paused');state.control.revision=2;state.control.desired_paused=0;const v=await service.snapshot(P);assert.equal(v.control.state,'pending');assert.equal(v.control.applied,false);assert.equal(v.control.observed_paused,true);});
test('control CAS stores one receipt and duplicate operation does not revise again',async()=>{const {state,service}=fixture(),input={operation_id:OP,expected_revision:1,paused:false};const first=await service.setControl(input,P),again=await service.setControl(input,P);assert.deepEqual(first,again);assert.equal(first.accepted,true);assert.equal(first.scope,'new_submissions_only');assert.deepEqual(first.desired,{revision:2,paused:false});assert.equal(state.control.revision,2);assert.equal(state.control.observed_paused,null);assert.equal(state.ops.length,1);assert.equal(state.events.length,1);assert.equal(state.events[0].code,'control_requested');assert.equal(state.modes[0],'read write');assert.match(state.calls[0].q,/ROLE xcontrol_operator/);});
test('revision conflict and reusing operation for different intent fail closed',async()=>{const {state,service}=fixture();await service.setControl({operation_id:OP,expected_revision:1,paused:false},P);await assert.rejects(service.setControl({operation_id:OP,expected_revision:1,paused:true},P),e=>e.code==='operation_conflict');await assert.rejects(service.setControl({operation_id:crypto.randomUUID(),expected_revision:1,paused:true},P),e=>e.code==='revision_conflict');assert.equal(state.ops.length,1);assert.equal(state.control.revision,2);});
test('diagnostic enqueues once without external calls and projects no lease token',async()=>{const {state,service}=fixture();const r=await service.enqueueDiagnostic({operation_id:OP},P);assert.deepEqual(await service.enqueueDiagnostic({operation_id:OP},P),r);assert.equal(state.tasks.length,1);assert.equal(state.tasks[0].status,'queued');const v=await service.snapshot(P);assert.equal(v.tasks[0].result,null);assert.equal(v.tasks[0].lease_token,undefined);assert.equal(v.tasks[0].lease_expires_at,undefined);assert.ok(state.calls.every(c=>!/(studio_|public\.|api_usage| posts)/.test(c.q)));});
test('diagnostic task revision starts at one after publication config has changed',async()=>{const {state,service}=fixture();await service.setControl({operation_id:OP,expected_revision:1,paused:false},P);await service.enqueueDiagnostic({operation_id:crypto.randomUUID()},P);assert.equal(state.control.revision,2);assert.equal(state.tasks[0].revision,1);assert.equal(state.events.at(-1).revision,1);});
test('impossible observed revision and task result state never become healthy',async()=>{const {state,service}=fixture();Object.assign(state.control,{observed_revision:2,observed_paused:1,observed_at:new Date(NOW).toISOString()});await assert.rejects(service.snapshot(P),e=>e.code==='stored_state_unavailable');Object.assign(state.control,{observed_revision:null,observed_paused:null,observed_at:null});await service.enqueueDiagnostic({operation_id:OP},P);state.tasks[0].status='succeeded';await assert.rejects(service.snapshot(P),e=>e.code==='stored_state_unavailable');state.tasks[0].status='queued';state.tasks[0].error_code='diagnostic_failed';await assert.rejects(service.snapshot(P),e=>e.code==='stored_state_unavailable');});
test('diagnostic successful result must be fixed no-side-effect contract',async()=>{const {state,service}=fixture();await service.enqueueDiagnostic({operation_id:OP},P);state.tasks[0].status='succeeded';const result={kind:'diagnostic_snapshot',scope:'central_control_only',database:'ok',publication_revision:1,desired_paused:true,external_calls:0};state.tasks[0].result_json=JSON.stringify(result);assert.deepEqual((await service.snapshot(P)).tasks[0].result,result);state.tasks[0].result_json=JSON.stringify({...result,secret:'private'});await assert.rejects(service.snapshot(P),e=>e.code==='stored_state_unavailable');});
test('operation lookup is read only; missing receipt remains null',async()=>{const {state,service}=fixture();assert.deepEqual(await service.getOperation({operation_id:OP},P),{operation:null});await service.setControl({operation_id:OP,expected_revision:1,paused:true},P);const {operation}=await service.getOperation({operation_id:OP},P);assert.equal(operation.status,'accepted');assert.equal(operation.response.accepted,true);assert.equal(operation.request_hash,undefined);assert.equal(state.modes.at(-1),'read only');});
test('unknown commit is not repeated and can be resolved by separate receipt read',async()=>{const {state,service}=fixture();state.failCommit=true;await assert.rejects(service.enqueueDiagnostic({operation_id:OP},P));assert.equal(state.tasks.length,1);assert.equal(state.ops.length,1);state.failCommit=false;assert.equal((await service.getOperation({operation_id:OP},P)).operation.status,'accepted');assert.equal(state.tasks.length,1);});
test('privilege and exact payload validation precede database access',async()=>{const {state,service}=fixture();for(const value of [{...P,producer:'chatgpt'},{...P,scopes:['central:read']}])await assert.rejects(service.setControl({operation_id:OP,expected_revision:1,paused:true},value),e=>e.status===403);for(const payload of [{operation_id:OP,expected_revision:1,paused:1},{operation_id:OP,expected_revision:1,paused:true,observed_paused:true},{operation_id:OP,expected_revision:0,paused:true}])await assert.rejects(service.setControl(payload,P),e=>e.code==='invalid_control_payload');await assert.rejects(service.enqueueDiagnostic({operation_id:OP,run_model:true},P));assert.equal(state.calls.length,0);});
test('feature and uncached database requirements precede connection',async()=>{let calls=0;for(const env of [{},{...ENV,CENTRAL_CONTROL_ENABLED:'false'},{...ENV,HYPERDRIVE_CACHE_DISABLED:'false'}]){const s=createCentralService(env,{connect:()=>{calls++;}});await assert.rejects(s.snapshot(P),e=>e.status===503);}assert.equal(calls,0);});
test('event pagination is ordered, bounded and strips arbitrary fields',async()=>{const {state,service}=fixture();state.events=[{seq:1,code:'module_observed',target_id:null,revision:null,created_at:new Date(NOW).toISOString(),raw_secret:'never'},{seq:2,code:'task_claimed',target_id:T,revision:1,created_at:new Date(NOW).toISOString()}];const v=await service.events({after:1},P);assert.equal(v.events.length,1);assert.equal(v.events[0].seq,2);assert.equal(v.cursor,2);assert.equal(v.has_more,false);assert.equal(v.events[0].raw_secret,undefined);await assert.rejects(service.events({after:-1},P));});
test('PostgreSQL integer overflow cursors are rejected before connecting',async()=>{const {state,service}=fixture();await assert.rejects(service.events({after:2147483648},P),e=>e.code==='invalid_event_cursor');assert.equal(state.calls.length,0);});
test('canonical hash uses shared sorted compact JSON',async()=>{assert.equal(await centralRequestHash({paused:false,kind:'set_publication',expected_revision:1}),await centralRequestHash({expected_revision:1,kind:'set_publication',paused:false}));assert.equal(await centralRequestHash({kind:'enqueue_diagnostic'}),'8de38ba0a494ac626d2ffb34a723e1019046a37a970d8d1c7dee9e45936f6549');});

// M2 contract tests use an isolated SQL recorder; native RLS parity is also
// exercised in PostgreSQL CI, rather than inferred from this fixture.
import {createWorkflowService,workflowHash,TASK_KINDS} from '../central-workflow-service.mjs';
import {validateConfig,safeJSON} from '../central-config.mjs';
test('publication scope defaults to all and only accepts explicit studio isolation',()=>{
 assert.equal(validateConfig({}).automation.publication_scope,'all');
 assert.equal(validateConfig({automation:{publication_scope:'studio_only'}}).automation.publication_scope,'studio_only');
 for(const value of [null,true,'studio','ALL',''])assert.throws(()=>validateConfig({automation:{publication_scope:value}}),e=>e.code==='invalid_configuration');
});
test('studio publication jobs are known for readback but cannot be forged by a generic console enqueue',async()=>{
 const {state,service}=workflowFixture();assert.ok(TASK_KINDS.includes('publish_studio'));
 assert.equal((await service.workflow(P)).capabilities.tasks.includes('publish_studio'),false);
 const count=state.calls.length;
 await assert.rejects(service.enqueueTask({operation_id:OP,kind:'publish_studio',payload:{publication_id:T},config_version:2,max_attempts:1},P),e=>e.code==='invalid_task_payload');
 assert.equal(state.calls.length,count);assert.equal(state.tasks.length,0);
});
test('pre-scope config snapshots keep their original signed intent and default to all inventory',async()=>{
 const {state,service}=workflowFixture();await service.setConfig({operation_id:OP,expected_version:1,value:{}},P);
 const legacy=JSON.parse(state.versions[1].config_json);delete legacy.automation.publication_scope;
 const raw=JSON.stringify(legacy);state.versions[1].config_json=raw;state.configuration.desired_json=raw;
 state.ops[0].request_hash='f2e23478a0f95904e6df44435693222a37a8043680943dd9dd45f2ede748bdca';
 assert.equal((await service.configVersion({version:2},P)).value.automation.publication_scope,'all');
 assert.equal(state.versions[1].config_json,raw);
 state.configuration.desired_json=JSON.stringify({...legacy,automation:{...legacy.automation,publication_scope:'studio_only'}});
 await assert.rejects(service.configVersion({version:2},P),e=>e.code==='central_configuration_invalid');
});
function workflowFixture(env={}){const state={calls:[],ops:[],tasks:[],switches:[{module:'global',revision:1,desired_paused:1,observed_revision:null,observed_paused:null,observed_at:null,updated_at:new Date(NOW).toISOString()}],configuration:{desired_version:1,desired_json:'{}',applied_version:0,applied_json:null,updated_at:new Date(NOW).toISOString(),applied_at:null},seq:0,modules:[],approvals:[],audit:[],sources:[],topics:[],drafts:[],postbox:[],postboxSync:[],versions:[{version:1,config_json:'{}',created_at:new Date(NOW).toISOString(),actor:'system:bootstrap',operation_id:null,restored_from:null}]};
 async function tx(strings,...v){const q=strings.join('?').replace(/\s+/g,' ').trim();state.calls.push({q,v});if(q.startsWith('SELECT h.version,h.config_json'))return state.versions.filter(h=>(v[0]===null||h.version===v[0])&&(v[1]===null||h.version<v[1])).sort((a,b)=>b.version-a.version).slice(0,v[2]).map(h=>{const o=state.ops.find(o=>o.id===h.operation_id),a=state.audit.find(a=>a.operation_id===h.operation_id);return {...h,operation_kind:o?.kind,operation_hash:o?.request_hash,operation_response:o?.response_json,operation_created_at:o?.created_at,audit_actor:a?.actor,audit_kind:a?.kind,audit_created_at:a?.created_at,current_desired_version:state.configuration.desired_version,current_desired_json:state.configuration.desired_json,current_applied_version:state.configuration.applied_version,current_applied_json:state.configuration.applied_json,restored_source:state.versions.find(s=>s.version===h.restored_from)?.version};});if(q.startsWith('INSERT INTO central_config_versions')){if(state.failHistoryInsert)throw Error('isolated history write failure');assert.ok(!state.versions.some(h=>h.version===v[0]));state.versions.push(Object.fromEntries(['version','config_json','created_at','actor','operation_id','restored_from'].map((k,i)=>[k,v[i]])));return[];}if(q.startsWith('SELECT revision FROM central_control'))return[{revision:1}];if(q.startsWith('SELECT id,kind,request_hash'))return state.ops.filter(o=>o.id===v[0]);if(q.startsWith('SELECT revision FROM central_switches'))return state.switches.filter(s=>s.module===v[0]);if(q.startsWith('SELECT desired_version FROM central_config'))return[state.configuration];if(q.startsWith('SELECT desired_version,desired_json'))return[state.configuration];if(q.startsWith('SELECT module,revision'))return state.switches;if(q.startsWith('SELECT details_json,observed_at FROM central_modules'))return state.modules.filter(m=>m.module==='publisher');if(q.startsWith('SELECT id,source_commit,source_tree,status,imported_count'))return state.postboxSync.slice(0,1);if(q.startsWith('SELECT i.post_id,i.revision'))return state.postbox.filter(r=>r.post_id>v[0]&&!state.postbox.some(n=>n.post_id===r.post_id&&n.revision>r.revision)).sort((a,b)=>a.post_id.localeCompare(b.post_id)).slice(0,v[1]);if(q.startsWith('SELECT i.*,p.status AS core_status'))return state.postbox.filter(r=>r.post_id===v[0]).sort((a,b)=>b.revision-a.revision).slice(0,1);if(q.startsWith('SELECT provider,period'))return[];if(q.startsWith('SELECT id,status,due_at FROM xautoposter.posts'))return[];if(q.startsWith('SELECT status,COUNT'))return[{status:'ready',count:2,next_due_at:null}];if(q.startsWith('SELECT operation_id,actor'))return state.audit;if(q.startsWith('INSERT INTO central_switches')){const old=state.switches.find(s=>s.module===v[0]);if(old)Object.assign(old,{revision:v[1],desired_paused:v[2],updated_at:v[3]});else state.switches.push({module:v[0],revision:v[1],desired_paused:v[2],updated_at:v[3],observed_revision:null,observed_paused:null,observed_at:null});return[];}if(q.startsWith('UPDATE central_config')){state.configuration.desired_version++;state.configuration.desired_json=v[0];return[];}if(q.startsWith('UPDATE central_control SET event_seq'))return[{event_seq:++state.seq}];if(q.startsWith('INSERT INTO central_events'))return[];if(q.startsWith('INSERT INTO central_operations')){state.ops.push({id:v[0],kind:v[1],request_hash:v[2],response_json:v[3],created_at:v[4]});return[];}if(q.startsWith('INSERT INTO central_owner_approvals')){state.approvals.push({task_id:v[0],operation_id:v[1],draft_id:v[2],revision:v[3],actor:v[4],account_id:v[5],channel_id:v[6]});return[];}if(q.startsWith('INSERT INTO central_audit')){state.audit.push({operation_id:v[0],actor:v[1],kind:v[2],target_id:v[3],created_at:v[4]});return[];}if(q.startsWith('INSERT INTO central_tasks')){state.tasks.push({id:v[0],kind:v[1],status:'queued',revision:1,attempt:0,payload_json:v[4],actor:v[5],config_version:v[6],max_attempts:v[7]});return[];}if(q.startsWith('SELECT id,kind,status,revision FROM central_tasks'))return state.tasks.filter(t=>t.id===v[0]);if(q.startsWith('UPDATE central_tasks SET cancel_requested=')){const t=state.tasks.find(t=>t.id===v[2]);t.cancel_requested=1;t.revision=v[0];return[];}if(q.startsWith('UPDATE central_tasks SET status=')){const t=state.tasks.find(t=>t.id===v[2]);t.status='cancelled';t.revision=v[0];return[];}if(q.startsWith('SELECT s.id,s.platform'))return state.sources;if(q.startsWith('SELECT id,revision,label,status'))return state.topics;if(q.startsWith('SELECT d.id,d.current_revision AS revision,d.status,d.updated_at,m.evidence_id,m.frozen'))return state.drafts;if(q.startsWith('SELECT s.*,r.payload_json'))return state.sources.filter(s=>s.id===v[0]);throw Error('Unexpected M2 SQL '+q);}
 const service=createWorkflowService({transaction:async(_write,fn)=>{const saved=structuredClone(state);try{return await fn(tx);}catch(error){const calls=state.calls;Object.assign(state,saved,{calls});throw error;}},clock:()=>NOW,env:{BUFFER_X_ACCOUNT_ID:'exact-account',BUFFER_CHANNEL_ID:'exact-channel',...env}});return{state,service};}
test('M2 switch command has actor audit, CAS, dedup and independent desired/observed state',async()=>{const{state,service}=workflowFixture(),input={operation_id:OP,module:'global',expected_revision:1,paused:false};const first=await service.setSwitch(input,P);assert.deepEqual(await service.setSwitch(input,P),first);assert.equal(state.ops.length,1);assert.equal(state.switches[0].revision,2);assert.equal(state.switches[0].observed_revision,null);assert.equal(state.audit[0].actor,P.sub);assert.equal(state.ops[0].request_hash,await workflowHash({kind:'set_switch',module:'global',expected_revision:1,paused:false,actor:P.sub}));await assert.rejects(service.setSwitch({...input,operation_id:crypto.randomUUID()},P),e=>e.code==='revision_conflict');await assert.rejects(service.setSwitch({...input,paused:true},P),e=>e.code==='operation_conflict');});
test('M2 config save normalizes desired defaults but never marks it applied',async()=>{const{state,service}=workflowFixture();const r=await service.setConfig({operation_id:OP,expected_version:1,value:{gemini:{max_hashtags:2}}},P);assert.equal(r.desired_version,2);assert.equal(state.configuration.applied_version,0);assert.equal(JSON.parse(state.configuration.desired_json).gemini.max_hashtags,2);assert.equal(state.audit[0].actor,P.sub);const status=await service.workflow(P);assert.equal(status.configuration.status,'pending');assert.equal(status.target.account_id,'exact-account');assert.equal(status.target.channel_id,'exact-channel');assert.equal(status.switches[0].applied,false);});
test('M2 unknown secrets, root authority, invalid ranges and private DB URLs never reach SQL',async()=>{const{state,service}=workflowFixture();for(const value of [{gemini:{api_key:'secret'}},{budget:{daily_micros:-1}},{secret_refs:{gemini:'EVIL'}},{gemini:{style:'postgres://user:secret@host'}},{arbitrary_shell:'rm'}])await assert.rejects(service.setConfig({operation_id:OP,expected_version:1,value},P));await assert.rejects(service.enqueueTask({operation_id:OP,kind:'service_action',payload:{module:'database',action:'restart'},config_version:null,max_attempts:1},P));assert.equal(state.calls.length,0);});
test('M2 collect/edit/audit/approval commands only enqueue bounded durable tasks and never invoke providers',async()=>{const{state,service}=workflowFixture();for(const[kind,payload]of [['collect_tikhub',{platform:'x'}],['edit_draft',{draft_id:T,expected_revision:1,body:'原文',hashtags:['#科技'],claims:[{statement:'归属观点',source_id:'x:1',quote:'原文'}]}],['audit_text',{draft_id:T,expected_revision:1}],['approve_draft',{draft_id:T,expected_revision:1,account_id:'exact-account',channel_id:'exact-channel'}]]){const r=await service.enqueueTask({operation_id:crypto.randomUUID(),kind,payload,config_version:2,max_attempts:1},P);assert.equal(r.kind,'enqueue_task');assert.ok(state.tasks.some(t=>t.id===r.task_id));}assert.ok(state.tasks.every(t=>t.actor===P.sub&&t.status==='queued'&&t.config_version===2));assert.equal(state.ops.length,4);assert.equal(state.approvals.length,1);assert.equal(state.approvals[0].actor,P.sub);assert.equal(state.approvals[0].draft_id,T);assert.equal(state.approvals[0].account_id,'exact-account');assert.ok(state.calls.every(c=>/^(SELECT|INSERT|UPDATE)/.test(c.q)));});
test('M2 task dedup reuses original task and changed actor is a conflicting intent',async()=>{const{state,service}=workflowFixture(),input={operation_id:OP,kind:'collect_tikhub',payload:{platform:'x'},config_version:2,max_attempts:1};const r=await service.enqueueTask(input,P);assert.deepEqual(await service.enqueueTask(input,P),r);assert.equal(state.tasks.length,1);await assert.rejects(service.enqueueTask(input,{...P,sub:'different@example.com'}),e=>e.code==='operation_conflict');});
test('M2 cancel affects queued task only, keeps receipt and cannot cancel unknown external result',async()=>{const{state,service}=workflowFixture();const r=await service.enqueueTask({operation_id:OP,kind:'build_topics',payload:{},config_version:1,max_attempts:1},P),op=crypto.randomUUID();const result=await service.cancelTask({operation_id:op,task_id:r.task_id,expected_revision:1},P);assert.equal(result.status,'cancelled');assert.deepEqual(await service.cancelTask({operation_id:op,task_id:r.task_id,expected_revision:1},P),result);state.tasks[0].status='uncertain';await assert.rejects(service.cancelTask({operation_id:crypto.randomUUID(),task_id:r.task_id,expected_revision:2},P),e=>e.code==='task_not_cancellable');});
test('M2 source/topic lists return summaries while detail keeps original provenance',async()=>{const{state,service}=workflowFixture();state.sources=[{id:'x:1',platform:'x',revision:1,current_revision:1,observed_at:new Date(NOW).toISOString(),payload_json:JSON.stringify({title:'<script>事件</script>',body:'未在列表传回的全文',platform:'x',external_id:'1',author:{handle:'Exact'},url:'https://x.com/Exact/status/1',provenance:{untrusted_content:true}})}];const list=await service.content({kind:'sources',after:'',limit:20},P);assert.equal(list.items[0].body,undefined);assert.equal(list.items[0].payload_json,undefined);const detail=await service.detail({kind:'source',id:'x:1'},P);assert.equal(detail.item.author.handle,'Exact');assert.equal(detail.item.body,'未在列表传回的全文');assert.ok(state.calls.every(c=>!c.q.includes('lease_token')));});
test('M2 canonical request hashes match real Python values including nested Chinese and scientific notation',async()=>{assert.equal(await workflowHash({kind:'set_switch',module:'global',paused:true,expected_revision:1,actor:P.sub}),'2effabb9d1bade3fd605f79dcc51e3742b1660c06ce067bb6e5a15b721c1c46f');assert.equal(await workflowHash({kind:'set_config',value:validateConfig({}),expected_version:1,actor:P.sub}),'60fc7b57dbd272c4a4c43d11a0f4886982764d35fb6012bd00abf992e01c7ded');assert.equal(await workflowHash({kind:'collect_tikhub',payload:{platform:'x'},config_version:2,max_attempts:1,actor:P.sub}),'7ace21956ad0870305e269adcc709f10e509196c84af1e07f473815623da5eb8');assert.equal(await workflowHash({value:{中文:{z:0.000001,a:[1,0.7]}},kind:'nested'}),'07a3a05d6f9cd54bfac05d34b2e3b63ed938de367f87678bc537677bd4a3c87b');});
test('M2 unavailable mutations, malformed cursors and read-only principals fail before connection',async()=>{const{state,service}=workflowFixture();for(const kind of ['generate_image','cancel_local','deploy_shell'])await assert.rejects(service.enqueueTask({operation_id:OP,kind,payload:{},config_version:1,max_attempts:1},P));await assert.rejects(service.content({kind:'sources',after:'',limit:999},P));await assert.rejects(service.setSwitch({operation_id:OP,module:'global',expected_revision:1,paused:true},{...P,scopes:['central:read']}));assert.equal(state.calls.length,0);assert.throws(()=>safeJSON({x:Infinity}));assert.throws(()=>safeJSON(JSON.parse('{"__proto__":{"unsafe":true}}')));});
test('M2 owner attestation insert occurs after operation receipt in the same transaction',async()=>{const{state,service}=workflowFixture();await service.enqueueTask({operation_id:OP,kind:'approve_draft',payload:{draft_id:T,expected_revision:8,account_id:'exact-account',channel_id:'exact-channel'},config_version:1,max_attempts:1},P);const op=state.calls.findIndex(c=>c.q.startsWith('INSERT INTO central_operations')),approval=state.calls.findIndex(c=>c.q.startsWith('INSERT INTO central_owner_approvals'));assert.ok(op>=0&&approval>op);assert.equal(state.approvals[0].revision,8);});
test('M6 media task control is closed until explicit runtime enablement and binds reviewed hash',async()=>{const closed=workflowFixture();for(const kind of ['generate_image','host_media','review_image'])await assert.rejects(closed.service.enqueueTask({operation_id:OP,kind,payload:{},config_version:1,max_attempts:1},P));assert.equal(closed.state.calls.length,0);const{state,service}=workflowFixture({CENTRAL_MEDIA_ENABLED:'true'}),asset='media_'+'a'.repeat(64);await service.enqueueTask({operation_id:OP,kind:'review_image',payload:{draft_id:T,expected_revision:9,media_id:asset,content_hash:'a'.repeat(64),force:true},config_version:1,max_attempts:1},P);assert.equal(state.tasks[0].kind,'review_image');assert.equal(JSON.parse(state.tasks[0].payload_json).content_hash,'a'.repeat(64));await assert.rejects(service.enqueueTask({operation_id:crypto.randomUUID(),kind:'review_image',payload:{draft_id:T,expected_revision:9,media_id:asset,content_hash:'b'.repeat(64),force:false},config_version:1,max_attempts:1},P));});
test('M2 running task cancellation requests a checkpoint stop without cancelling remote effects',async()=>{const{state,service}=workflowFixture();state.tasks.push({id:T,status:'running',revision:3,lease_token:'private',result_json:null});const r=await service.requestCancel({operation_id:OP,task_id:T,expected_revision:3},P);assert.equal(r.status,'cancel_requested');assert.equal(r.remote_cancelled,false);assert.equal(state.tasks[0].status,'running');assert.equal(state.tasks[0].cancel_requested,1);assert.equal(state.tasks[0].lease_token,'private');assert.equal(state.tasks[0].revision,4);assert.equal(state.audit[0].actor,P.sub);assert.equal(state.ops[0].request_hash,await workflowHash({kind:'request_cancel',task_id:T,expected_revision:3,actor:P.sub}));assert.deepEqual(await service.requestCancel({operation_id:OP,task_id:T,expected_revision:3},P),r);});
test('M3 console topic actions bind exact source selection and revisions without invoking models',async()=>{const{state,service}=workflowFixture();for(const[kind,payload]of [['edit_topic',{topic_id:'topic_a',expected_revision:3,label:'修正名称',status:'pinned'}],['merge_topics',{topic_ids:[{id:'topic_a',revision:3},{id:'topic_b',revision:2}],label:'同一事件'}],['split_topic',{topic_id:'topic_a',expected_revision:3,source_ids:['x:1'],label:'新进展'}],['block_source',{source_id:'x:1',force:true}],['set_runtime_pause',{force:true}]])await service.enqueueTask({operation_id:crypto.randomUUID(),kind,payload,config_version:null,max_attempts:1},P);assert.equal(state.tasks.length,5);assert.ok(state.tasks.every(t=>t.status==='queued'));assert.equal(state.audit.length,5);await assert.rejects(service.enqueueTask({operation_id:crypto.randomUUID(),kind:'merge_topics',payload:{topic_ids:[{id:'topic_a',revision:0}],label:'错误'},config_version:null,max_attempts:1},P));});
test('publish_now is an owner write for exactly one post id and is not a remote-management flag',async()=>{const {state,service}=workflowFixture();const payload={post_id:T};const receipt=await service.enqueueTask({operation_id:OP,kind:'publish_now',payload,config_version:2,max_attempts:1},P);assert.equal(receipt.accepted,true);assert.equal(state.tasks[0].kind,'publish_now');assert.equal(state.tasks[0].max_attempts,1);assert.deepEqual(JSON.parse(state.tasks[0].payload_json),payload);assert.equal(state.audit[0].kind,'enqueue_task');assert.equal(state.audit[0].actor,P.sub);const flow=await service.workflow(P);assert.equal(flow.capabilities.tasks.includes('publish_now'),true);assert.equal(flow.capabilities.remote_edit,false);for(const input of [{operation_id:crypto.randomUUID(),kind:'publish_now',payload:{},config_version:2,max_attempts:1},{operation_id:crypto.randomUUID(),kind:'publish_now',payload:{post_id:T,text:'另一条'},config_version:2,max_attempts:1},{operation_id:crypto.randomUUID(),kind:'publish_now',payload,config_version:2,max_attempts:2},{operation_id:crypto.randomUUID(),kind:'publish_now',payload,config_version:null,max_attempts:1}])await assert.rejects(service.enqueueTask(input,P));await assert.rejects(service.enqueueTask({operation_id:crypto.randomUUID(),kind:'publish_now',payload,config_version:2,max_attempts:1},{...P,scopes:['central:read']}),e=>e.status===403);});
test('M5 remote management is closed by default and enabled writes bind a read fingerprint and exact target',async()=>{const closed=workflowFixture();for(const kind of ['edit_remote','cancel_remote'])await assert.rejects(closed.service.enqueueTask({operation_id:OP,kind,payload:{},config_version:1,max_attempts:1},P));assert.equal(closed.state.calls.length,0);const{state,service}=workflowFixture({CENTRAL_REMOTE_MANAGEMENT_ENABLED:'true'}),payload={post_id:T,remote_id:'remote-post',expected_remote_fingerprint:'c'.repeat(64),account_id:'exact-account',channel_id:'exact-channel',patch:{due_at:'2026-10-27T10:00:00Z'}};await service.enqueueTask({operation_id:OP,kind:'edit_remote',payload,config_version:1,max_attempts:1},P);assert.equal(state.tasks[0].kind,'edit_remote');assert.equal(JSON.parse(state.tasks[0].payload_json).expected_remote_fingerprint,'c'.repeat(64));await assert.rejects(service.enqueueTask({operation_id:crypto.randomUUID(),kind:'edit_remote',payload:{...payload,patch:{text:'绕过重审的正文变更'}},config_version:1,max_attempts:1},P));});
test('M5 calendar preview reuses original algorithm and only actual fresh publisher config, never exposing seed',async()=>{const{state,service}=workflowFixture(),schedule={mode:'fixed',timezone:'Asia/Shanghai',slots:['09:37','18:43']};state.modules=[{module:'publisher',observed_at:new Date(NOW).toISOString(),details_json:JSON.stringify({schedule})}];const flow=await service.workflow(P);assert.equal(flow.schedule_preview.state,'available');assert.deepEqual(flow.schedule_preview.days[0].slots,['09:37','18:43']);assert.equal(flow.schedule_preview.days.length,2);assert.equal(flow.schedule_preview.random_seed,undefined);state.modules[0].observed_at=new Date(NOW-91000).toISOString();assert.equal((await service.workflow(P)).schedule_preview.state,'unknown');});

test('generic cancelTask rejects studio publication without changing task or receipts',async()=>{
 for(const status of ['queued','running']){
  const {state,service}=workflowFixture();
  state.tasks.push({id:T,kind:'publish_studio',status,revision:3,cancel_requested:0,lease_token:status==='running'?'fixture-lease':null,result_json:null});
  const before=structuredClone({tasks:state.tasks,ops:state.ops,audit:state.audit,seq:state.seq});
  await assert.rejects(service.cancelTask({operation_id:OP,task_id:T,expected_revision:3},P),e=>e.code==='task_not_cancellable'&&e.status===409);
  assert.deepEqual({tasks:state.tasks,ops:state.ops,audit:state.audit,seq:state.seq},before);
  assert.equal(state.calls.some(({q})=>/^(UPDATE|INSERT|DELETE)/.test(q)),false);
 }
});
test('generic requestCancel rejects studio publication without requesting a stop or emitting receipts',async()=>{
 for(const status of ['queued','running']){
  const {state,service}=workflowFixture();
  state.tasks.push({id:T,kind:'publish_studio',status,revision:3,cancel_requested:0,lease_token:status==='running'?'fixture-lease':null,result_json:null});
  const before=structuredClone({tasks:state.tasks,ops:state.ops,audit:state.audit,seq:state.seq});
  await assert.rejects(service.requestCancel({operation_id:OP,task_id:T,expected_revision:3},P),e=>e.code==='task_not_cancellable'&&e.status===409);
  assert.deepEqual({tasks:state.tasks,ops:state.ops,audit:state.audit,seq:state.seq},before);
  assert.equal(state.calls.some(({q})=>/^(UPDATE|INSERT|DELETE)/.test(q)),false);
 }
});

function workflowCommand(kind,payload,extra={}){
 return {operation_id:crypto.randomUUID(),kind,payload,config_version:null,max_attempts:1,...extra};
}
const RELEASE_SHA='b'.repeat(40),PREFLIGHT_DIGEST='c'.repeat(64);
function releasePayload(kind){
 return kind==='release_preflight'?{action:'deploy',candidate_sha:RELEASE_SHA}:
  {preflight_id:T,preflight_digest:PREFLIGHT_DIGEST,candidate_sha:RELEASE_SHA};
}

test('M3 detail collection preserves the exact owner selection and provider options in a queued task',async()=>{
 const {state,service}=workflowFixture();
 const payload={platform:'zhihu',mode:'detail',query:'123456789',source_id:'zhihu:123456789',
  options:{detail_type:'question_answers',order:'updated'}};
 const input=workflowCommand('collect_tikhub',payload,{config_version:7});
 const receipt=await service.enqueueTask(input,P);
 assert.equal(receipt.accepted,true);
 assert.equal(receipt.kind,'enqueue_task');
 assert.equal(receipt.eligible,undefined);
 assert.equal(state.tasks.length,1);
 assert.equal(state.tasks[0].id,receipt.task_id);
 assert.equal(state.tasks[0].status,'queued');
 assert.equal(state.tasks[0].config_version,7);
 assert.equal(state.tasks[0].actor,P.sub);
 assert.deepEqual(JSON.parse(state.tasks[0].payload_json),payload);
 assert.equal(state.ops[0].request_hash,await workflowHash({kind:'collect_tikhub',payload,
  config_version:7,max_attempts:1,actor:P.sub}));
 assert.equal(state.audit[0].target_id,receipt.task_id);
 assert.ok(state.calls.every(c=>/^(SELECT|INSERT|UPDATE)/.test(c.q)));
 assert.equal(state.calls.filter(c=>c.q.startsWith('INSERT INTO central_tasks')).length,1);
});

test('M3 collection requests cannot replace configured call limits or costs and invalid detail input never reaches SQL',async()=>{
 const {state,service}=workflowFixture();
 const base={platform:'zhihu',mode:'detail',query:'123',options:{detail_type:'question'}};
 for(const field of ['max_calls','cost_micros_per_call','max_pages','max_items','limits','daily_micros','per_call_micros']){
  await assert.rejects(service.enqueueTask(workflowCommand('collect_tikhub',{...base,[field]:0}),P),
   e=>e.code==='invalid_task_payload',field);
 }
 for(const payload of [
  {...base,mode:'search'}, {...base,mode:'arbitrary_endpoint'}, {...base,query:''},
  {...base,query:'x'.repeat(201)}, {...base,query:123}, {...base,options:[]},
  {...base,options:null}, {...base,options:'detail_type=question'}, {...base,platform:'other'},
  {platform:'zhihu',source_id:'zhihu:123'}, {platform:'zhihu',options:{}},
 ])await assert.rejects(service.enqueueTask(workflowCommand('collect_tikhub',payload),P),
  e=>e.code==='invalid_task_payload');
 assert.equal(state.calls.length,0);
 assert.equal(state.tasks.length,0);
});

test('M7 release preflight and execution remain closed unless their exact independent flags are enabled',async()=>{
 const cases=[
  [{},false,false],
  [{CENTRAL_MAINTENANCE_ENABLED:'true'},false,false],
  [{CENTRAL_RELEASE_EXECUTION_ENABLED:'true'},false,false],
  [{CENTRAL_RELEASE_ENABLED:'TRUE',CENTRAL_RELEASE_EXECUTION_ENABLED:'true'},false,false],
  [{CENTRAL_RELEASE_ENABLED:true,CENTRAL_RELEASE_EXECUTION_ENABLED:true},false,false],
  [{CENTRAL_RELEASE_ENABLED:'true'},true,false],
  [{CENTRAL_RELEASE_ENABLED:'true',CENTRAL_RELEASE_EXECUTION_ENABLED:'false'},true,false],
  [{CENTRAL_RELEASE_ENABLED:'true',CENTRAL_RELEASE_EXECUTION_ENABLED:'true'},true,true],
 ];
 for(const [env,preflight,execution] of cases){
  const {state,service}=workflowFixture(env);
  for(const kind of ['release_preflight','deploy_release','rollback_release']){
   const enabled=kind==='release_preflight'?preflight:execution;
   const before=state.calls.length;
   if(enabled){
    const receipt=await service.enqueueTask(workflowCommand(kind,releasePayload(kind)),P);
    assert.equal(state.tasks.find(t=>t.id===receipt.task_id).kind,kind);
   }else{
    await assert.rejects(service.enqueueTask(workflowCommand(kind,releasePayload(kind)),P),
     e=>e.code==='invalid_task_payload');
    assert.equal(state.calls.length,before);
   }
  }
  const status=await service.workflow(P);
  assert.equal(status.capabilities.release_preflight,preflight);
  assert.equal(status.capabilities.deployment,execution);
  assert.equal(status.capabilities.tasks.includes('release_preflight'),preflight);
  assert.equal(status.capabilities.tasks.includes('deploy_release'),execution);
  assert.equal(status.capabilities.tasks.includes('rollback_release'),execution);
  if(!env.CENTRAL_MAINTENANCE_ENABLED)assert.equal(status.capabilities.maintenance,false);
 }
});

test('M7 release task payloads require exact commit and preflight proofs with a single authorized attempt',async()=>{
 const {state,service}=workflowFixture({CENTRAL_RELEASE_ENABLED:'true',CENTRAL_RELEASE_EXECUTION_ENABLED:'true'});
 for(const kind of ['release_preflight','deploy_release','rollback_release']){
  const valid=releasePayload(kind);
  for(const max_attempts of [0,2,3,10,true])await assert.rejects(
   service.enqueueTask(workflowCommand(kind,valid,{max_attempts}),P),e=>e.code==='invalid_task_payload');
  for(const candidate_sha of ['main','b'.repeat(39),'b'.repeat(41),'B'.repeat(40),'main; deploy']){
   await assert.rejects(service.enqueueTask(workflowCommand(kind,{...valid,candidate_sha}),P),
    e=>e.code==='invalid_task_payload');
  }
  for(const extra of [{skip_checks:true},{script:'/tmp/untrusted.sh'},{database_restore:true},
   {resume_publisher:true},{actor:'owner:forged'},{branch:'feature'}]){
   await assert.rejects(service.enqueueTask(workflowCommand(kind,{...valid,...extra}),P),
    e=>e.code==='invalid_task_payload');
  }
  for(const missing of Object.keys(valid)){
   const payload={...valid};delete payload[missing];
   await assert.rejects(service.enqueueTask(workflowCommand(kind,payload),P));
  }
 }
 for(const action of ['restore','restart','publish'])await assert.rejects(
  service.enqueueTask(workflowCommand('release_preflight',{...releasePayload('release_preflight'),action}),P),
  e=>e.code==='invalid_task_payload');
 for(const kind of ['deploy_release','rollback_release']){
  for(const preflight_digest of ['c'.repeat(63),'C'.repeat(64),''])await assert.rejects(
   service.enqueueTask(workflowCommand(kind,{...releasePayload(kind),preflight_digest}),P));
  await assert.rejects(service.enqueueTask(workflowCommand(kind,{...releasePayload(kind),preflight_id:'../../receipt'}),P));
 }
 assert.equal(state.calls.length,0);
 assert.equal(state.tasks.length,0);
});

test('M7 preflight for rollback and release approvals bind actor payload and operation receipt without claiming deployment',async()=>{
 const {state,service}=workflowFixture({CENTRAL_RELEASE_ENABLED:'true',CENTRAL_RELEASE_EXECUTION_ENABLED:'true'});
 for(const kind of ['release_preflight','deploy_release','rollback_release']){
  const payload=kind==='release_preflight'?{action:'rollback',candidate_sha:RELEASE_SHA}:releasePayload(kind);
  const input=workflowCommand(kind,payload),first=await service.enqueueTask(input,P);
  assert.deepEqual(await service.enqueueTask(input,P),first);
  const task=state.tasks.find(t=>t.id===first.task_id),op=state.ops.find(o=>o.id===input.operation_id);
  assert.equal(task.status,'queued');
  assert.equal(task.max_attempts,1);
  assert.equal(task.actor,P.sub);
  assert.deepEqual(JSON.parse(task.payload_json),payload);
  assert.equal(op.request_hash,await workflowHash({kind,payload,config_version:null,max_attempts:1,actor:P.sub}));
  assert.deepEqual(JSON.parse(op.response_json),first);
  assert.equal(first.deployed,undefined);
  assert.equal(first.eligible,undefined);
  const altered={...input,payload:{...payload,candidate_sha:'d'.repeat(40)}};
  await assert.rejects(service.enqueueTask(altered,P),e=>e.code==='operation_conflict');
  await assert.rejects(service.enqueueTask(input,{...P,sub:'different-owner@example.com'}),
   e=>e.code==='operation_conflict');
 }
 assert.equal(state.tasks.length,3);
 assert.equal(state.ops.length,3);
 assert.equal(state.audit.length,3);
 assert.ok(state.audit.every(a=>a.actor===P.sub&&a.kind==='enqueue_task'));
});

test('M7 release commands require the console owner write scope before any database access',async()=>{
 const {state,service}=workflowFixture({CENTRAL_RELEASE_ENABLED:'true',CENTRAL_RELEASE_EXECUTION_ENABLED:'true'});
 for(const kind of ['release_preflight','deploy_release','rollback_release']){
  for(const principal of [{...P,scopes:['central:read']},{...P,producer:'chatgpt'},{...P,sub:''}]){
   await assert.rejects(service.enqueueTask(workflowCommand(kind,releasePayload(kind)),principal),
    e=>e.code==='owner_scope_required'&&e.status===403);
  }
 }
 assert.equal(state.calls.length,0);
});

test('M7 generic task enqueue cannot forge the dedicated encrypted credential command even with every optional flag enabled',async()=>{
 const {state,service}=workflowFixture({CENTRAL_MAINTENANCE_ENABLED:'true',CENTRAL_RELEASE_ENABLED:'true',
  CENTRAL_RELEASE_EXECUTION_ENABLED:'true',CENTRAL_CREDENTIALS_ENABLED:'true',CENTRAL_MEDIA_ENABLED:'true',
  CENTRAL_REMOTE_MANAGEMENT_ENABLED:'true'});
 for(const payload of [{request_id:OP},{provider:'gemini',action:'revoke'},
  {request_id:OP,owner_authorized:true},{request_id:OP,envelope:{algorithm:'fake'}}]){
  await assert.rejects(service.enqueueTask(workflowCommand('credential_change',payload),P),
   e=>e.code==='invalid_task_payload');
 }
 assert.equal(state.calls.length,0);
 const status=await service.workflow(P);
 assert.equal(status.capabilities.tasks.includes('credential_change'),false);
 assert.equal(status.capabilities.credential_rotation,false);
 assert.equal(state.tasks.length,0);
 assert.equal(state.ops.length,0);
});

test('O01 configuration history is paginated metadata with separately validated snapshots',async()=>{
 const {state,service}=workflowFixture();
 const original=await service.configHistory({limit:20,before_version:null},P);
 assert.equal(original.items.length,1);assert.equal(original.items[0].version,1);assert.equal(original.items[0].value,undefined);
 const value=validateConfig({gemini:{style:'新规则'},budget:{daily_micros:2000,monthly_micros:5000,per_call_micros:1000}});
 await service.setConfig({operation_id:OP,expected_version:1,value},P);
 const page=await service.configHistory({limit:1,before_version:null},P);
 assert.deepEqual(page.items.map(v=>v.version),[2]);assert.equal(page.has_more,true);assert.equal(page.next_before_version,2);
 assert.deepEqual((await service.configHistory({limit:1,before_version:2},P)).items.map(v=>v.version),[1]);
 const calls=state.calls.length,snapshot=await service.configVersion({version:2},P);
 assert.deepEqual(snapshot.value,value);assert.equal(snapshot.actor,P.sub);assert.equal(snapshot.restored_from,null);
 assert.ok(state.calls.slice(calls).every(c=>c.q.startsWith('SELECT')));
 assert.ok(!JSON.stringify(page).includes('新规则'));
});
test('O01 restore creates a new pending version and cannot rewind applied state, pause or history',async()=>{
 const {state,service}=workflowFixture(),value=validateConfig({gemini:{style:'待恢复的新规则'}});
 await service.setConfig({operation_id:OP,expected_version:1,value},P);
 state.configuration.applied_version=2;state.configuration.applied_json=state.configuration.desired_json;
 const immutable=structuredClone(state.versions),input={operation_id:crypto.randomUUID(),expected_version:2,version:1};
 const receipt=await service.restoreConfig(input,P);
 assert.deepEqual(receipt,{operation_id:input.operation_id,kind:'set_config',accepted:true,desired_version:3,status:'pending'});
 assert.equal(state.configuration.desired_version,3);assert.equal(state.configuration.applied_version,2);
 assert.deepEqual(JSON.parse(state.configuration.desired_json),validateConfig({}));
 assert.deepEqual(state.versions.slice(0,2),immutable);assert.equal(state.versions[2].restored_from,1);
 assert.equal(state.switches[0].desired_paused,1);assert.equal(state.tasks.length,0);
 assert.deepEqual(await service.restoreConfig(input,P),receipt);assert.equal(state.versions.length,3);
 assert.equal((await service.configVersion({version:3},P)).restored_from,1);
 await assert.rejects(service.restoreConfig({...input,version:2},P),e=>e.code==='operation_conflict');
 await assert.rejects(service.restoreConfig({...input,operation_id:crypto.randomUUID()},P),e=>e.code==='revision_conflict');
 assert.equal(state.versions.length,3);
});
test('O01 history validation rejects corrupted value, receipt, actor and current-state bindings',async()=>{
 for(const corrupt of [
  s=>{const v=JSON.parse(s.versions[1].config_json);v.gemini.style='被篡改';s.versions[1].config_json=JSON.stringify(v);},
  s=>{s.audit[0].actor='other@example.com';},
  s=>{s.ops[0].response_json=JSON.stringify({operation_id:OP,kind:'set_config',accepted:true,desired_version:900,status:'pending'});},
  s=>{s.ops[0].request_hash='0'.repeat(64);},
  s=>{s.configuration.desired_json=JSON.stringify(validateConfig({gemini:{style:'漂移'}}));},
  s=>{s.versions[1].operation_id=null;},
 ]){
  const {state,service}=workflowFixture();await service.setConfig({operation_id:OP,expected_version:1,value:{}},P);corrupt(state);
  await assert.rejects(service.configVersion({version:2},P),e=>e.code==='central_configuration_invalid');
  await assert.rejects(service.restoreConfig({operation_id:crypto.randomUUID(),expected_version:2,version:2},P),e=>e.code==='central_configuration_invalid');
  assert.equal(state.configuration.desired_version,2);
 }
});
test('O01 save and immutable history insert are one transaction',async()=>{
 const {state,service}=workflowFixture();state.failHistoryInsert=true;
 await assert.rejects(service.setConfig({operation_id:OP,expected_version:1,value:{}},P));
 assert.equal(state.configuration.desired_version,1);assert.equal(state.configuration.desired_json,'{}');
 assert.equal(state.versions.length,1);assert.equal(state.ops.length,0);assert.equal(state.audit.length,0);assert.equal(state.seq,0);
});
test('O01 invalid history pages, identifiers and read-only restores fail before SQL',async()=>{
 const {state,service}=workflowFixture();
 for(const input of [{limit:0,before_version:null},{limit:51,before_version:null},{limit:20,before_version:0},{limit:20,before_version:1,extra:true}])await assert.rejects(service.configHistory(input,P));
 for(const version of [0,-1,'1',2147483648])await assert.rejects(service.configVersion({version},P));
 await assert.rejects(service.restoreConfig({operation_id:OP,expected_version:1,version:1},{...P,scopes:['central:read']}),e=>e.status===403);
 assert.equal(state.calls.length,0);
 await assert.rejects(service.configVersion({version:99},P),e=>e.code==='config_version_not_found');
});
test('O01 real Python float snapshot hash remains readable without JS number reserialization',async()=>{
 const {state,service}=workflowFixture();await service.setConfig({operation_id:OP,expected_version:1,value:{gemini:{temperature:1}}},P);
 const raw=state.versions[1].config_json.replace('"temperature":1,','"temperature":1.0,');
 assert.notEqual(raw,state.versions[1].config_json);
 state.versions[1].config_json=raw;state.configuration.desired_json=raw;
 // Computed by actual Python request_hash(validate_config(temperature=1.0)).
 state.ops[0].request_hash='4f1319a62083e098344b259d092ffe80136bccb364136d30fd702cf88850a5d3';
 assert.equal((await service.configVersion({version:2},P)).value.gemini.temperature,1);
});
test('O01 same restore operation accepts verified Python numeric spelling but no different intent',async()=>{
 const {state,service}=workflowFixture();await service.setConfig({operation_id:OP,expected_version:1,value:{gemini:{temperature:1}}},P);
 state.versions[1].config_json=state.versions[1].config_json.replace('"temperature":1,','"temperature":1.0,');state.configuration.desired_json=state.versions[1].config_json;state.ops[0].request_hash='4f1319a62083e098344b259d092ffe80136bccb364136d30fd702cf88850a5d3';
 const input={operation_id:crypto.randomUUID(),expected_version:2,version:2},receipt=await service.restoreConfig(input,P);
 state.versions[2].config_json=state.versions[2].config_json.replace('"temperature":1,','"temperature":1.0,');state.configuration.desired_json=state.versions[2].config_json;
 // Actual Python request_hash for the same actor/source/expected version.
 state.ops[1].request_hash='6bdf7a6900e9b28549a570e9436f3ec398821ea8bc3a34a450472e81c65e6855';
 assert.deepEqual(await service.restoreConfig(input,P),receipt);assert.equal(state.versions.length,3);
 for(const [changed,principal]of [[{...input,version:1},P],[{...input,expected_version:1},P],[input,{...P,sub:'another@example.com'}]])await assert.rejects(service.restoreConfig(changed,principal),e=>e.code==='operation_conflict');
 await assert.rejects(service.setConfig({operation_id:input.operation_id,expected_version:2,value:{gemini:{temperature:1}}},P),e=>e.code==='operation_conflict');
 state.audit[1].actor='tampered@example.com';await assert.rejects(service.restoreConfig(input,P),e=>e.code==='central_configuration_invalid');
});

test('Postbox configuration is closed, bounded, fixed-source and exclusive with legacy providers',async()=>{
 const {state,service}=workflowFixture();const c=validateConfig({});assert.deepEqual(c.postbox,{enabled:false,auto_accept:false,cleanup_after_upload:true,interval_seconds:60,max_weighted_length:280});
 for(const postbox of [{enabled:1},{auto_accept:'true'},{cleanup_after_upload:0},{interval_seconds:59},{interval_seconds:86401},{max_weighted_length:0},{max_weighted_length:281},{repository:'other/repo'},{branch:'other'},{api_key:'offline-not-a-key'}])assert.throws(()=>validateConfig({postbox}));
 for(const other of [{tikhub:{enabled:true}},{gemini:{enabled:true}},{tikhub:{platforms:{x:{enabled:true}}}}])assert.throws(()=>validateConfig({postbox:{enabled:true},...other}));
 assert.equal(validateConfig({postbox:{enabled:true,auto_accept:true}}).postbox.auto_accept,true);assert.equal(state.calls.length,0);
 await service.setConfig({operation_id:OP,expected_version:1,value:{postbox:{enabled:true}}},P);assert.equal(JSON.parse(state.configuration.desired_json).postbox.enabled,true);assert.equal(state.configuration.applied_version,0);
});
test('Postbox durable commands bind owner, applied configuration and immutable revision with one attempt',async()=>{
 const {state,service}=workflowFixture();for(const[kind,payload]of [['sync_postbox',{}],['approve_postbox',{post_id:T,expected_revision:7}],['reject_postbox',{post_id:T,expected_revision:8}]]){
  const input=workflowCommand(kind,payload,{config_version:2}),receipt=await service.enqueueTask(input,P);assert.deepEqual(await service.enqueueTask(input,P),receipt);
  const task=state.tasks.find(t=>t.id===receipt.task_id);assert.equal(task.kind,kind);assert.equal(task.actor,P.sub);assert.equal(task.config_version,2);assert.deepEqual(JSON.parse(task.payload_json),payload);assert.equal(task.max_attempts,1);
  await assert.rejects(service.enqueueTask(input,{...P,sub:'another@example.com'}),e=>e.code==='operation_conflict');
 }
 assert.equal(state.tasks.length,3);assert.equal(state.ops.length,3);assert.equal(state.audit.length,3);assert.ok(state.calls.every(c=>/^(SELECT|INSERT|UPDATE)/.test(c.q)));
 const closed=workflowFixture();for(const[kind,payload]of [['sync_postbox',{repository:'other/repo'}],['approve_postbox',{post_id:T}],['approve_postbox',{post_id:T,expected_revision:0}],['approve_postbox',{post_id:T,expected_revision:7,account_id:'other'}],['reject_postbox',{post_id:'../../unsafe',expected_revision:1}]])await assert.rejects(closed.service.enqueueTask(workflowCommand(kind,payload,{config_version:2}),P));
 for(const extra of [{max_attempts:2},{config_version:null}])await assert.rejects(closed.service.enqueueTask(workflowCommand('sync_postbox',{}, {config_version:2,...extra}),P));
 await assert.rejects(closed.service.enqueueTask(workflowCommand('sync_postbox',{}, {config_version:2}),{...P,scopes:['central:read']}),e=>e.status===403);assert.equal(closed.state.calls.length,0);
});
test('Postbox list selects latest revision and detail exposes exact body plus safe original-alt previews only',async()=>{
 const {state,service}=workflowFixture({CONSOLE_ORIGIN:'https://console.example.com'}),row={post_id:T,revision:7,status:'accepted',source_commit:'a'.repeat(40),source_tree:'b'.repeat(40),source_path:'inbox/'+T,content_hash:'c'.repeat(64),preview:'摘要',text:'正文原样\n#科技 <script>资料</script>',images_json:JSON.stringify([{path:'images/a.png',alt_text:'原始说明',asset:{storage_key:'/private/local/a.png'}}]),accepted_json:JSON.stringify({owner:'owner@example.com',approved_at:new Date(NOW).toISOString(),config_version:2,content_hash:'c'.repeat(64),images:[{path:'images/a.png',alt_text:'原始说明 <img onerror=1>',asset:{sha256:'d'.repeat(64),public_url:'https://console.example.com/central-media/a.png?signature=fixture',storage_key:'/private/local/a.png',width:640,height:480,receipt:{request_headers:'private'}}},{alt_text:'外域原始说明',asset:{public_url:'https://other.example/central-media/a.png?signature=never-expose'}}]}),core_post_id:T,core_status:'queued',remote_id:'remote-1',due_at:new Date(NOW+1000).toISOString(),submitted_at:new Date(NOW).toISOString(),cleanup_status:'conflict',cleanup_error:'postbox_source_changed',updated_at:new Date(NOW).toISOString()};
 state.postbox=[{...row,revision:6},row];const list=await service.content({kind:'postbox',after:'',limit:20},P);assert.equal(list.items.length,1);assert.equal(list.items[0].revision,7);assert.equal(list.items[0].preview,'摘要');assert.equal(list.items[0].text,undefined);assert.equal(list.items[0].accepted_json,undefined);assert.equal(list.items[0].images,undefined);
 const detail=await service.detail({kind:'postbox',id:T},P);assert.equal(detail.item.text,row.text);assert.equal(detail.item.images[0].alt_text,'原始说明 <img onerror=1>');assert.equal(detail.item.images[0].preview_url,'/central-media/a.png?signature=fixture');assert.equal(detail.item.images[1].preview_url,null);assert.equal(detail.item.receipt.remote_id,'remote-1');assert.equal(detail.item.cleanup_status,'conflict');const output=JSON.stringify(detail);assert.ok(!output.includes('/private/local'));assert.ok(!output.includes('request_headers'));assert.ok(!output.includes('never-expose'));assert.ok(!output.includes('other.example'));assert.ok(state.calls.some(c=>c.q.includes('NOT EXISTS')&&c.q.includes('newer.revision>i.revision')));
});
test('Postbox pending image never invents an uploaded preview and sync status is observed evidence',async()=>{
 const {state,service}=workflowFixture({CONSOLE_ORIGIN:'https://console.example.com'});state.postbox=[{post_id:T,revision:1,status:'pending',text:'原文',images_json:JSON.stringify([{alt_text:'提交者图片',asset:{storage_key:'/private/source.png'}}]),source_commit:'a'.repeat(40),updated_at:new Date(NOW).toISOString()}];state.postboxSync=[{id:OP,status:'failed',error_code:'postbox_source_unavailable',imported_count:0,created_at:new Date(NOW).toISOString(),finished_at:new Date(NOW).toISOString()}];const d=await service.detail({kind:'postbox',id:T},P);assert.equal(d.item.images[0].preview_url,null);assert.equal(d.item.images[0].alt_text,'提交者图片');assert.equal(d.item.cleanup_status,'not_requested');assert.equal(d.item.receipt.remote_id,null);
 const f=await service.workflow(P);assert.equal(f.postbox.last_sync.status,'failed');assert.equal(f.postbox.last_sync.error_code,'postbox_source_unavailable');assert.equal(f.postbox.repository,'lesanderst2of-hash/x-');assert.equal(f.postbox.branch,'postbox');assert.equal(f.switches.find(s=>s.module==='postbox').desired_paused,true);assert.ok(f.capabilities.tasks.includes('sync_postbox'));assert.ok(state.calls.every(c=>/^SELECT/.test(c.q)));
});
test('Postbox default extension preserves verified legacy immutable config JSON and original operation hash',async()=>{
 const {state,service}=workflowFixture();await service.setConfig({operation_id:OP,expected_version:1,value:{}},P);const legacy=JSON.parse(state.versions[1].config_json);delete legacy.postbox;delete legacy.automation.publication_scope;const raw=JSON.stringify(legacy);state.versions[1].config_json=raw;state.configuration.desired_json=raw;
 // Frozen Python request_hash of the pre-postbox complete default schema.
 state.ops[0].request_hash='338212335bcd081f9f2b4780a0a77b739a77d97f6f6910c853268900041c76a0';
 assert.equal((await service.configVersion({version:2},P)).value.postbox.enabled,false);assert.equal((await service.workflow(P)).configuration.desired.postbox.auto_accept,false);assert.equal(state.versions[1].config_json,raw);assert.equal(state.ops[0].request_hash,'338212335bcd081f9f2b4780a0a77b739a77d97f6f6910c853268900041c76a0');
 state.ops[0].request_hash='0'.repeat(64);await assert.rejects(service.configVersion({version:2},P),e=>e.code==='central_configuration_invalid');
});

test('Postbox pending hosted asset can provide a real same-origin preview without exposing local bytes metadata',async()=>{const {state,service}=workflowFixture({CONSOLE_ORIGIN:'https://console.example.com'});state.postbox=[{post_id:T,revision:1,status:'pending',text:'提交原文',hosting_state:'verified',images_json:'[]',hosted_json:JSON.stringify([{alt_text:'提交者图片说明',asset:{sha256:'e'.repeat(64),public_url:'https://console.example.com/central-media/source.png?signature=fixture',storage_key:'/private/source.png',hosting_status:'verified'}}])}];const result=await service.detail({kind:'postbox',id:T},P);assert.equal(result.item.images[0].preview_url,'/central-media/source.png?signature=fixture');assert.equal(result.item.images[0].alt_text,'提交者图片说明');assert.equal(result.item.images[0].hosting_status,'verified');assert.ok(!JSON.stringify(result).includes('/private/source.png'));});
