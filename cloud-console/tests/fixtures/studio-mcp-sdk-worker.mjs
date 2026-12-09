/* LOCAL TEST FIXTURE ONLY. No credentials, database, AI, publication or network. */
import { createStudioMCP } from '../../studio-mcp.mjs';
import { StudioAuthError } from '../../studio-mcp-auth.mjs';
const BRIEF='48ebe117-850e-4d55-b1a0-88ab1699dfbb',DRAFT='49ebe117-850e-4d55-b1a0-88ab1699dfbb';
const calls=[],operations=new Map();let latest=null,targetFlags=null;
const service={
 async listCandidates(args){calls.push('list');return {candidates:[{id:BRIEF,title:'离线真实运行夹具',source_status:'source_only'}],window:{limit:50,has_more:false},query:args.query};},
 async getBrief(){calls.push('brief');return {brief:{id:BRIEF},sources:[{id:'source:offline',title:'固定测试资料',text:'这段正文是本机离线测试资料，不是生产来源。'}],draft:latest?.draft??null,continuation:{state:latest?'continue_draft':'new_draft',can_save:true,save_context:{brief_id:BRIEF,draft_id:latest?.draft.id??null,expected_revision:latest?.draft.revision??0,selection_required:true},next_tool:'save_draft_revision'}};},
 async findDrafts(){calls.push('find');return {drafts:latest?[latest.draft]:[]};},
 async workbenchOverview(){calls.push('overview');return {scope:'private_workbench_recent_window',production:{posting_paused:null,budget:null},model_api_calls:0};},
 async saveDraft(args){calls.push('save');if(!operations.has(args.operation_id)){latest={operation_id:args.operation_id,draft:{id:args.draft_id??DRAFT,brief_id:args.brief_id,revision:args.expected_revision+1,text:args.text,claims:args.claims,status:'editing'},selection:args.selection};operations.set(args.operation_id,latest);}return operations.get(args.operation_id);},
 async getDraftStatus(){calls.push('status');return latest??{draft:null};},
 async getOperation(args){calls.push('operation');const response=operations.get(args.operation_id);return {operation:response?{id:args.operation_id,kind:'create',status:'complete',response}:null};},
};
const worker=createStudioMCP({
 verify:async request=>{
  const auth=request.headers.get('Authorization');
  if(!['Bearer offline-owner','Bearer offline-reader'].includes(auth))throw new StudioAuthError(401,'authorization_required');
  return Object.freeze({sub:'owner|offline',scopes:Object.freeze(auth==='Bearer offline-owner'?['studio:read','studio:write']:['studio:read']),producer:'chatgpt'});
 },
 serviceFactory:async()=>service,
});
export default {
 async fetch(request,env,ctx){
  const path=new URL(request.url).pathname;
  if(path==='/__fixture/state')return Response.json({calls:[...calls],stored_operations:operations.size,model_api_calls:0,publications:0,targetFlags});
  if(path==='/__fixture/eval'){
   let blocked=false;try{new Function('return 1')();}catch{blocked=true;}
   return Response.json({dynamic_eval_blocked:blocked});
  }
  // Miniflare's local proxy replaces Host with its loopback address. Model the
  // fixed edge host only for this exact test origin and a verified local proxy;
  // the production adapter and all other target values retain their checks.
  const host=request.headers.get('Host')||'';
  if(new URL(request.url).origin==='https://studio.example.org'&&/^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?$/.test(host)){
   const headers=new Headers(request.headers);headers.set('Host','studio.example.org');request=new Request(request,{headers});
  }
  targetFlags={origin_matches:new URL(request.url).origin==='https://studio.example.org',host_matches:!request.headers.get('Host')||request.headers.get('Host')==='studio.example.org',origin_header_allowed:!request.headers.get('Origin')||request.headers.get('Origin')==='https://chatgpt.com'};
  return worker.fetch(request,env,ctx);
 },
};
