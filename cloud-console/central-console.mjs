/* Owner-only central panel. Feature flag defaults closed, including API writes. */
import {createCentralService,CentralError} from './central-service.mjs';
import {credentialBrowserModule} from './central-credentials.mjs';
import {WorkflowError} from './central-config.mjs';
const ASSETS=new Set(['/central','/central.js','/central.css','/central-credentials.js']);
const HOME_PATHS=new Set(['/','/index.html']);
const PATHS=new Set([...ASSETS,'/api/central','/api/central/events','/api/central/operation','/api/central/control','/api/central/diagnostic','/api/central/workflow','/api/central/content','/api/central/detail','/api/central/switch','/api/central/config','/api/central/config-history','/api/central/config-version','/api/central/config-restore','/api/central/task','/api/central/cancel','/api/central/request-cancel','/api/central/credentials']);
const CSP="default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'";
function protect(r){const h=new Headers(r.headers);for(const[k,v]of Object.entries({'Cache-Control':'no-store, private, max-age=0',Pragma:'no-cache','Content-Security-Policy':CSP,'X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Strict-Transport-Security':'max-age=31536000','Permissions-Policy':'camera=(), microphone=(), geolocation=()'}))h.set(k,v);h.delete('Access-Control-Allow-Origin');return new Response(r.body,{status:r.status,headers:h});}
const json=(v,status=200)=>protect(Response.json(v,{status}));
const equal=(a,b)=>typeof a==='string'&&typeof b==='string'&&a.length===b.length&&[...a].reduce((n,c,i)=>n|(c.charCodeAt(0)^b.charCodeAt(i)),0)===0;
function config(env){try{const team=new URL(env.TEAM_DOMAIN),origin=new URL(env.CONSOLE_ORIGIN);if(team.origin!==env.TEAM_DOMAIN||team.protocol!=='https:'||!/^[a-z0-9-]+\.cloudflareaccess\.com$/.test(team.hostname)||origin.origin!==env.CONSOLE_ORIGIN||origin.protocol!=='https:'||origin.username||origin.password||origin.port||typeof env.OWNER_EMAIL!=='string'||!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(env.OWNER_EMAIL)||!/^[A-Za-z0-9_-]{16,256}$/.test(env.POLICY_AUD||''))throw Error();return {team:team.origin,origin:origin.origin,owner:env.OWNER_EMAIL.toLowerCase(),aud:env.POLICY_AUD};}catch{throw new CentralError('console_configuration_unavailable',503);}}
function query(url,key){if([...url.searchParams.keys()].length!==1||url.searchParams.getAll(key).length!==1)throw new CentralError('invalid_query');return url.searchParams.get(key);}
async function readBody(request){const reader=request.body?.getReader();if(!reader)throw new CentralError('json_required');let size=0;const chunks=[];try{for(;;){const{done,value}=await reader.read();if(done)break;size+=value.length;if(size>(new URL(request.url).pathname==='/api/central/config'||new URL(request.url).pathname==='/api/central/credentials'?32768:8192)){await reader.cancel();throw new CentralError('body_too_large',413);}chunks.push(value);}}finally{reader.releaseLock();}const bytes=new Uint8Array(size);let offset=0;for(const chunk of chunks){bytes.set(chunk,offset);offset+=chunk.length;}try{return JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(bytes));}catch{throw new CentralError('invalid_json');}}
export function createCentralConsole({base,authenticate,centralServiceFactory=createCentralService,connect,clock=Date.now}){
  if(!base?.fetch||typeof authenticate!=='function')throw Error('explicit_base_and_authentication_required');
  return {async fetch(request,env,ctx){const url=new URL(request.url),home=env.CENTRAL_CONTROL_ENABLED==='true'&&HOME_PATHS.has(url.pathname)&&['GET','HEAD'].includes(request.method);if(!home&&!PATHS.has(url.pathname))return base.fetch(request,env,ctx);try{
    const cfg=config(env);if(url.origin!==cfg.origin)throw new CentralError('origin_mismatch',403);let session;
    try{session=await authenticate(request,cfg);}catch(error){if([401,403].includes(error?.status))throw new CentralError('owner_login_required',error.status);throw error;}
    if(session?.identity?.email!==cfg.owner||!/^[a-f0-9]{64}$/.test(session?.csrf_token||''))throw new CentralError('owner_login_required',403);
    if(home)return protect(new Response(null,{status:302,headers:{Location:'/central'}}));
    if(url.pathname==='/central-credentials.js'){if(request.method!=='GET'||url.search)throw new CentralError('not_found',404);return protect(new Response(credentialBrowserModule(),{headers:{'Content-Type':'text/javascript; charset=utf-8'}}));}
    if(ASSETS.has(url.pathname)){if(request.method!=='GET'||url.search||!env.ASSETS?.fetch)throw new CentralError('not_found',404);return protect(await env.ASSETS.fetch(request));}
    if(env.CENTRAL_CONTROL_ENABLED!=='true'){if(request.method==='GET'&&url.pathname==='/api/central'&&!url.search)return json({version:1,state:'disabled',observed_at:new Date(clock()).toISOString(),capabilities:{set_publication:false,enqueue_diagnostic:false},control:null,tasks:[],modules:[],remote_queue:{state:'unknown',verified:false}});throw new CentralError('central_control_disabled',503);}
    const service=centralServiceFactory(env,{connect,clock}),p={sub:cfg.owner,scopes:['central:read','central:write'],producer:'console'};
    if(request.method==='GET'){
      if(url.pathname==='/api/central'&&!url.search)return json(await service.snapshot(p));
      if(url.pathname==='/api/central/credentials'&&!url.search)return json(await service.credentials(p));
      if(url.pathname==='/api/central/workflow'&&!url.search)return json(await service.workflow(p));
      if(url.pathname==='/api/central/config-history'){
        const params=url.searchParams;if([...params.keys()].some(k=>!['before_version','limit'].includes(k))||['before_version','limit'].some(k=>params.getAll(k).length>1))throw new CentralError('invalid_query');
        const limit=params.get('limit')??'20',before=params.get('before_version');
        if(!/^[1-9][0-9]?$/.test(limit)||before!==null&&!/^[1-9][0-9]{0,9}$/.test(before))throw new CentralError('invalid_page');
        return json(await service.configHistory({limit:Number(limit),before_version:before===null?null:Number(before)},p));
      }
      if(url.pathname==='/api/central/config-version'){
        const version=query(url,'version');if(!/^[1-9][0-9]{0,9}$/.test(version||''))throw new CentralError('invalid_query');
        return json(await service.configVersion({version:Number(version)},p));
      }
      if(url.pathname==='/api/central/content'){
        const params=url.searchParams;if([...params.keys()].some(k=>!['kind','after','limit'].includes(k))||['kind','after','limit'].some(k=>params.getAll(k).length>1))throw new CentralError('invalid_query');
        const limit=params.get('limit')??'20';if(!/^[1-9][0-9]?$/.test(limit))throw new CentralError('invalid_page');
        return json(await service.content({kind:params.get('kind'),after:params.get('after')??'',limit:Number(limit)},p));
      }
      if(url.pathname==='/api/central/detail'){
        if([...url.searchParams.keys()].length!==2||['kind','id'].some(k=>url.searchParams.getAll(k).length!==1))throw new CentralError('invalid_query');
        return json(await service.detail({kind:url.searchParams.get('kind'),id:url.searchParams.get('id')},p));
      }
      if(url.pathname==='/api/central/task')return json(await service.getTask({task_id:query(url,'id')},p));
      if(url.pathname==='/api/central/operation')return json(await service.getOperation({operation_id:query(url,'id')},p));
      if(url.pathname==='/api/central/events'){const value=query(url,'after');if(!/^(0|[1-9][0-9]{0,15})$/.test(value||'')||!Number.isSafeInteger(Number(value)))throw new CentralError('invalid_event_cursor');return json(await service.events({after:Number(value)},p));}
      throw new CentralError('invalid_query');
    }
    if(request.method!=='POST'||url.search||request.headers.get('Origin')!==cfg.origin||!equal(request.headers.get('X-CSRF-Token'),session.csrf_token)||request.headers.get('Content-Type')?.split(';')[0].trim()!=='application/json'||request.headers.get('Sec-Fetch-Site')&&request.headers.get('Sec-Fetch-Site')!=='same-origin')throw new CentralError('write_verification_failed',403);
    const input=await readBody(request);
    if(url.pathname==='/api/central/control')return json(await service.setControl(input,p),202);
    if(url.pathname==='/api/central/diagnostic')return json(await service.enqueueDiagnostic(input,p),202);
    for(const [path,method]of [['switch','setSwitch'],['config','setConfig'],['config-restore','restoreConfig'],['task','enqueueTask'],['cancel','cancelTask'],['request-cancel','requestCancel'],['credentials','changeCredential']])if(url.pathname==='/api/central/'+path)return json(await service[method](input,p),202);
    throw new CentralError('not_found',404);
  }catch(error){return json({error:error instanceof CentralError||error instanceof WorkflowError?error.code:'central_unavailable',notice:'受理不代表实际生效。结果不明时请按操作编号查询；系统不会自动重试写入。'},error instanceof CentralError||error instanceof WorkflowError?error.status:503);}}};
}
