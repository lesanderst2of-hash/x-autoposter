import {createCredentialsService} from './central-credentials.mjs';
import {createWorkflowService,TASK_KINDS} from './central-workflow-service.mjs';
import {canonicalJSON,safeJSON} from './central-config.mjs';
/* Central control M1. Database only: no collection, model or publication client. */
const UUID=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const KINDS=new Set(['set_publication','enqueue_diagnostic','set_switch','set_config','enqueue_task','cancel_task','request_cancel']);
const TASK_STATES=new Set(['queued','running','succeeded','failed','cancelled','uncertain']);
const EVENTS=new Set(['control_requested','publication_observed','diagnostic_queued','task_claimed','task_renewed','task_succeeded','task_failed','task_cancelled','task_recovered','module_observed','switch_requested','switch_observed','task_queued','task_uncertain','task_retry','config_requested','config_applied','budget_reserved','budget_settled','task_cancel_requested']);
const MODULES=['central_worker','console','authentication','api_access','database','postbox','tikhub_xiaohongshu','tikhub_zhihu','tikhub_bilibili','tikhub_x','topics','gemini_text','gemini_image','media','drafts','scheduler','publisher','buffer','server','budget','configuration','deployment','backups','alerts','analytics','mcp'];
const TTL=90000;
export class CentralError extends Error{constructor(code,status=400){super(code);this.code=code;this.status=status;}}
const exact=(v,keys)=>v!==null&&typeof v==='object'&&!Array.isArray(v)&&Object.keys(v).length===keys.length&&keys.every(k=>Object.hasOwn(v,k));
const integer=(n,min=0)=>Number.isSafeInteger(n)&&n>=min&&n<=2147483647;
const id=v=>{if(typeof v!=='string'||!UUID.test(v))throw new CentralError('invalid_operation_id');return v;};
function stamp(v){if(typeof v!=='string'||!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(v)||!Number.isFinite(Date.parse(v))||new Date(v).toISOString()!==v)throw new CentralError('stored_state_unavailable',503);return v;}
function bool(v){if(v===0||v===false)return false;if(v===1||v===true)return true;throw new CentralError('stored_state_unavailable',503);}
function parse(v){if(typeof v!=='string'||v.length>4096)throw new CentralError('stored_state_unavailable',503);try{return JSON.parse(v);}catch{throw new CentralError('stored_state_unavailable',503);}}
function principal(p,write=false){if(p?.producer!=='console'||typeof p.sub!=='string'||!p.sub||!Array.isArray(p.scopes)||!p.scopes.includes('central:read')||write&&!p.scopes.includes('central:write'))throw new CentralError('owner_scope_required',403);}
export async function centralRequestHash(payload){return [...new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(canonicalJSON(payload))))].map(n=>n.toString(16).padStart(2,'0')).join('');}
async function defaultConnect(env){const {default:postgres}=await import('postgres');return postgres(env.HYPERDRIVE.connectionString,{max:1,fetch_types:false,prepare:true,connect_timeout:5,idle_timeout:5});}
export function createCentralService(env,{connect=defaultConnect,clock=Date.now}={}){
  const now=()=>new Date(clock()).toISOString();
  const fresh=value=>{if(!value)return false;const age=clock()-Date.parse(value);return age>=-5000&&age<=TTL;};
  function enabled(){if(env.CENTRAL_CONTROL_ENABLED!=='true')throw new CentralError('central_control_disabled',503);if(env.HYPERDRIVE_CACHE_DISABLED!=='true'||typeof env.HYPERDRIVE?.connectionString!=='string')throw new CentralError('central_control_not_configured',503);}
  async function transaction(write,fn){enabled();let sql;try{sql=await connect(env);return await sql.begin(write?'read write':'read only',async tx=>{
    if(write)await tx`SET LOCAL ROLE xcontrol_operator`;else await tx`SET LOCAL ROLE xcontrol_reader`;
    await tx`SET LOCAL search_path TO xcontrol,pg_catalog`;
    await tx`SET LOCAL statement_timeout TO '5000ms'`;await tx`SET LOCAL lock_timeout TO '1000ms'`;
    return fn(tx);
  });}finally{if(sql)try{await sql.end({timeout:2});}catch{/* A receipt lookup, never a retry, resolves a lost commit response. */}}}
  function controlDTO(row){
    if(!row||!integer(row.revision,1)||!integer(row.event_seq))throw new CentralError('control_state_unavailable',503);
    const desired=bool(row.desired_paused),updated=stamp(row.updated_at),observed=row.observed_at===null?null:stamp(row.observed_at);
    const revision=row.observed_revision===null?null:row.observed_revision,paused=row.observed_paused===null?null:bool(row.observed_paused);
    if(revision!==null&&(!integer(revision,1)||revision>row.revision)||[revision,paused,observed].some(v=>v===null)&&![revision,paused,observed].every(v=>v===null))throw new CentralError('stored_state_unavailable',503);
    const isFresh=fresh(observed),applied=isFresh&&revision===row.revision&&paused===desired;
    return {scope:'new_submissions_only',revision:row.revision,desired_paused:desired,desired_updated_at:updated,
      observed_revision:revision,observed_paused:paused,observed_at:observed,fresh:isFresh,applied,
      state:observed===null?'unknown':!isFresh?'stale':applied?(paused?'paused':'running'):'pending'};
  }
  function moduleDetails(value){const details=value?safeJSON(JSON.parse(value),4096):{};if(details.schedule&&typeof details.schedule==='object')delete details.schedule.random_seed;return details;}
  function diagnosticResult(value){if(value===null)return null;const r=parse(value);if(!exact(r,['kind','scope','database','publication_revision','desired_paused','external_calls'])||r.kind!=='diagnostic_snapshot'||r.scope!=='central_control_only'||r.database!=='ok'||!integer(r.publication_revision,1)||typeof r.desired_paused!=='boolean'||r.external_calls!==0)throw new CentralError('stored_state_unavailable',503);return r;}
  function taskDTO(r){if(!r||!TASK_KINDS.includes(r.kind)||!TASK_STATES.has(r.status)||!integer(r.revision,1)||!integer(r.attempt))throw new CentralError('stored_state_unavailable',503);
    if(r.kind!=='diagnostic_snapshot'&&((r.status==='succeeded'&&(r.result_json===null||r.error_code!==null))||(['failed','uncertain'].includes(r.status)&&(r.result_json!==null||typeof r.error_code!=='string'||!/^[a-z_]{1,80}$/.test(r.error_code)))||(['queued','running'].includes(r.status)&&(r.result_json!==null||r.error_code!==null))||(r.status==='cancelled'&&(r.result_json!==null||r.error_code!=='task_cancelled'))))throw new CentralError('stored_state_unavailable',503);
    if(r.kind==='diagnostic_snapshot'&&(r.status==='succeeded'?(r.result_json===null||r.error_code!==null):r.status==='failed'?(r.result_json!==null||r.error_code!=='diagnostic_failed'):r.status==='cancelled'?(r.result_json!==null||r.error_code!=='task_cancelled'):(r.result_json!==null||r.error_code!==null)))throw new CentralError('stored_state_unavailable',503);
    return {id:id(r.id),kind:r.kind,status:r.status,revision:r.revision,attempt:r.attempt,created_at:stamp(r.created_at),updated_at:stamp(r.updated_at),error_code:r.error_code,cancel_requested:r.cancel_requested===1||r.cancel_requested===true,result:r.kind==='diagnostic_snapshot'?diagnosticResult(r.result_json):r.result_json===null?null:safeJSON(JSON.parse(r.result_json),8192)};}
  function operationDTO(r){if(!r)return null;if(!KINDS.has(r.kind))throw new CentralError('stored_state_unavailable',503);const v=parse(r.response_json);if(v.operation_id!==id(r.id)||v.kind!==r.kind||v.accepted!==true)throw new CentralError('stored_state_unavailable',503);
    if(r.kind==='set_publication'){if(!exact(v,['operation_id','kind','accepted','scope','desired'])||v.scope!=='new_submissions_only'||!exact(v.desired,['revision','paused'])||!integer(v.desired.revision,1)||typeof v.desired.paused!=='boolean')throw new CentralError('stored_state_unavailable',503);}
    else if(r.kind==='enqueue_diagnostic'&&(!exact(v,['operation_id','kind','accepted','task_id'])||!UUID.test(v.task_id||'')))throw new CentralError('stored_state_unavailable',503);
    if(r.kind==='set_switch'&&(!exact(v,['operation_id','kind','accepted','module','desired'])||!['global',...MODULES].includes(v.module)||!exact(v.desired,['revision','paused'])||!integer(v.desired.revision,1)||typeof v.desired.paused!=='boolean'))throw new CentralError('stored_state_unavailable',503);
    if(r.kind==='set_config'&&(!exact(v,['operation_id','kind','accepted','desired_version','status'])||!integer(v.desired_version,1)||v.status!=='pending'))throw new CentralError('stored_state_unavailable',503);
    if(r.kind==='enqueue_task'&&(!exact(v,['operation_id','kind','accepted','task_id'])||!UUID.test(v.task_id||'')))throw new CentralError('stored_state_unavailable',503);
    if(r.kind==='cancel_task'&&(!exact(v,['operation_id','kind','accepted','task_id','revision','status'])||!UUID.test(v.task_id||'')||!integer(v.revision,1)||v.status!=='cancelled'))throw new CentralError('stored_state_unavailable',503);
    if(r.kind==='request_cancel'&&(!exact(v,['operation_id','kind','accepted','task_id','revision','status','remote_cancelled'])||!UUID.test(v.task_id||'')||!integer(v.revision,1)||!['cancelled','cancel_requested'].includes(v.status)||v.remote_cancelled!==false))throw new CentralError('stored_state_unavailable',503);
    return {id:r.id,kind:r.kind,status:'accepted',created_at:stamp(r.created_at),response:v};
  }
  async function operation(tx,op,hash=null){const row=(await tx`SELECT id,kind,request_hash,response_json,created_at FROM central_operations WHERE id=${op}`)[0];if(row&&hash&&row.request_hash!==hash)throw new CentralError('operation_conflict',409);return operationDTO(row);}
  async function event(tx,code,target,revision,time){const result=await tx`UPDATE central_control SET event_seq=event_seq+1 WHERE id=1 RETURNING event_seq`;const seq=result[0]?.event_seq;if(!integer(seq,1))throw new CentralError('control_state_unavailable',503);await tx`INSERT INTO central_events(seq,code,target_id,revision,created_at) VALUES(${seq},${code},${target},${revision},${time})`;}
  return {
    ...createWorkflowService({transaction,clock,env}),
    ...createCredentialsService({transaction,clock,env}),
    async snapshot(p){principal(p);return transaction(false,async tx=>{
      const row=(await tx`SELECT * FROM central_control WHERE id=1`)[0],control=controlDTO(row);
      const tasks=(await tx`SELECT id,kind,status,revision,attempt,created_at,updated_at,error_code,result_json,cancel_requested FROM central_tasks ORDER BY created_at DESC,id LIMIT 20`).map(taskDTO);
      const observed=await tx`SELECT module,observed_at,status,error_code,details_json FROM central_modules`;
      const modules=MODULES.map(module=>{const r=['console','authentication','api_access','database'].includes(module)?{module,observed_at:new Date(clock()).toISOString(),status:'ok',error_code:null,details_json:JSON.stringify({observation:'authenticated_console_read'})}:observed.find(r=>r.module===module),implemented=['postbox','central_worker','publisher'].includes(module)||Boolean(r),at=r?stamp(r.observed_at):null,isFresh=implemented&&fresh(at);return {module,implemented,observed_at:at,details:moduleDetails(r?.details_json),fresh:isFresh,state:!implemented?'unavailable':!r?'unknown':!isFresh?'stale':r.status==='ok'?'ok':'error',error_code:implemented&&typeof r?.error_code==='string'&&/^[a-z_]{1,80}$/.test(r.error_code)?r.error_code:null};});
      return {version:1,state:'available',observed_at:now(),freshness_seconds:TTL/1000,event_cursor:row.event_seq,database:'connected',control,tasks,modules,
        capabilities:{set_publication:true,enqueue_diagnostic:true},remote_queue:{state:'unknown',verified:false,notice:'Buffer 既有排期未核验；暂停仅阻止新的提交，不能保证已排期帖子停止。'}};
    });},
    async events(input,p){principal(p);if(!exact(input,['after'])||!integer(input.after))throw new CentralError('invalid_event_cursor');return transaction(false,async tx=>{
      const rows=await tx`SELECT seq,code,target_id,revision,created_at FROM central_events WHERE seq>${input.after} ORDER BY seq LIMIT 50`;
      const events=rows.map(r=>{if(!integer(r.seq,1)||!EVENTS.has(r.code)||r.revision!==null&&!integer(r.revision,1))throw new CentralError('stored_state_unavailable',503);return {seq:r.seq,code:r.code,target_id:r.target_id===null?null:MODULES.includes(r.target_id)||r.target_id==='global'?r.target_id:id(r.target_id),revision:r.revision,created_at:stamp(r.created_at)};});
      return {observed_at:now(),events,cursor:events.at(-1)?.seq??input.after,has_more:events.length===50};
    });},
    async getTask(input,p){principal(p);if(!exact(input,['task_id']))throw new CentralError('invalid_task_payload');const key=id(input.task_id);return transaction(false,async tx=>{const row=(await tx`SELECT id,kind,status,revision,attempt,created_at,updated_at,error_code,result_json,cancel_requested FROM central_tasks WHERE id=${key}`)[0];if(!row)throw new CentralError('task_not_found',404);return {task:taskDTO(row)};});},
    async getOperation(input,p){principal(p);if(!exact(input,['operation_id']))throw new CentralError('invalid_operation_payload');const op=id(input.operation_id);return transaction(false,async tx=>({operation:await operation(tx,op)}));},
    async setControl(input,p){principal(p,true);if(!exact(input,['operation_id','expected_revision','paused'])||!integer(input.expected_revision,1)||typeof input.paused!=='boolean')throw new CentralError('invalid_control_payload');const op=id(input.operation_id),hash=await centralRequestHash({kind:'set_publication',expected_revision:input.expected_revision,paused:input.paused});return transaction(true,async tx=>{
      const row=(await tx`SELECT * FROM central_control WHERE id=1 FOR UPDATE`)[0];controlDTO(row);
      const prior=await operation(tx,op,hash);if(prior)return prior.response;
      if(row.revision!==input.expected_revision)throw new CentralError('revision_conflict',409);
      const revision=row.revision+1;if(!integer(revision,1))throw new CentralError('revision_exhausted',409);const time=now();
      await tx`UPDATE central_control SET revision=${revision},desired_paused=${input.paused?1:0},updated_at=${time} WHERE id=1`;
      const result={operation_id:op,kind:'set_publication',accepted:true,scope:'new_submissions_only',desired:{revision,paused:input.paused}};
      await tx`INSERT INTO central_operations(id,kind,request_hash,response_json,created_at) VALUES(${op},'set_publication',${hash},${JSON.stringify(result)},${time})`;
      await tx`INSERT INTO central_audit(operation_id,actor,kind,target_id,created_at) VALUES(${op},${p.sub},'set_publication',${null},${time})`;
      await event(tx,'control_requested',op,revision,time);return result;
    });},
    async enqueueDiagnostic(input,p){principal(p,true);if(!exact(input,['operation_id']))throw new CentralError('invalid_diagnostic_payload');const op=id(input.operation_id),hash=await centralRequestHash({kind:'enqueue_diagnostic'});return transaction(true,async tx=>{
      const row=(await tx`SELECT * FROM central_control WHERE id=1 FOR UPDATE`)[0];controlDTO(row);const prior=await operation(tx,op,hash);if(prior)return prior.response;
      const task=crypto.randomUUID(),time=now(),result={operation_id:op,kind:'enqueue_diagnostic',accepted:true,task_id:task};
      await tx`INSERT INTO central_tasks(id,kind,status,revision,attempt,created_at,updated_at) VALUES(${task},'diagnostic_snapshot','queued',${1},0,${time},${time})`;
      await tx`INSERT INTO central_operations(id,kind,request_hash,response_json,created_at) VALUES(${op},'enqueue_diagnostic',${hash},${JSON.stringify(result)},${time})`;
      await event(tx,'diagnostic_queued',task,1,time);return result;
    });},
  };
}
