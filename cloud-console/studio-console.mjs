/* Human review entrypoint. Access protects every asset and API, including when disabled. */
import {createStudioService,connectDefault,StudioError} from './studio-service.mjs';
import {createPublicationService,publicationTarget} from './studio-publication.mjs';
const ASSETS=new Set(['/studio','/studio.js','/studio.css']);
const PATHS=new Set([...ASSETS,'/api/studio','/api/studio/brief','/api/studio/draft','/api/studio/operation','/api/studio/save','/api/studio/review','/api/studio/publication/prepare','/api/studio/publication/confirm','/api/studio/publication/status']);
const CSP="default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'";
function protect(response){const h=new Headers(response.headers);for(const [k,v]of Object.entries({'Cache-Control':'no-store, private, max-age=0',Pragma:'no-cache','Content-Security-Policy':CSP,'X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Strict-Transport-Security':'max-age=31536000','Permissions-Policy':'camera=(), microphone=(), geolocation=()'}))h.set(k,v);h.delete('Access-Control-Allow-Origin');return new Response(response.body,{status:response.status,headers:h});}
const json=(data,status=200)=>protect(Response.json(data,{status}));
const equal=(a,b)=>typeof a==='string'&&typeof b==='string'&&a.length===b.length&&[...a].reduce((n,c,i)=>n|(c.charCodeAt(0)^b.charCodeAt(i)),0)===0;
function config(env){try{const team=new URL(env.TEAM_DOMAIN),origin=new URL(env.CONSOLE_ORIGIN);
  if(team.origin!==env.TEAM_DOMAIN||team.protocol!=='https:'||!/^[a-z0-9-]+\.cloudflareaccess\.com$/.test(team.hostname)||origin.origin!==env.CONSOLE_ORIGIN||origin.protocol!=='https:'||origin.username||origin.password||origin.port||typeof env.OWNER_EMAIL!=='string'||!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(env.OWNER_EMAIL)||!/^[A-Za-z0-9_-]{16,256}$/.test(env.POLICY_AUD||''))throw Error();
  return {team:team.origin,origin:origin.origin,owner:env.OWNER_EMAIL.toLowerCase(),aud:env.POLICY_AUD};
}catch{throw new StudioError('console_configuration_unavailable',503);}}
async function body(request){
  const reader=request.body?.getReader();if(!reader)throw new StudioError('json_required');let size=0;const chunks=[];
  try{for(;;){const {done,value}=await reader.read();if(done)break;size+=value.length;if(size>600000){await reader.cancel();throw new StudioError('body_too_large',413);}chunks.push(value);}}finally{reader.releaseLock();}
  const bytes=new Uint8Array(size);let offset=0;for(const chunk of chunks){bytes.set(chunk,offset);offset+=chunk.length;}
  try{return JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(bytes));}catch{throw new StudioError('invalid_json');}
}
function query(url,key){if([...url.searchParams.keys()].length!==1||url.searchParams.getAll(key).length!==1)throw new StudioError('invalid_query');return url.searchParams.get(key);}
export function createStudioConsole({base,authenticate,serviceFactory=createStudioService,publicationFactory=createPublicationService,connect,clock=Date.now}){
  if(!base?.fetch||typeof authenticate!=='function')throw Error('explicit_base_and_authentication_required');
  return {async fetch(request,env,ctx){
    const url=new URL(request.url);if(!PATHS.has(url.pathname))return base.fetch(request,env,ctx);
    try{
      const cfg=config(env);if(url.origin!==cfg.origin)throw new StudioError('origin_mismatch',403);
      let session;
      try{session=await authenticate(request,cfg);}catch(error){if([401,403].includes(error?.status))throw new StudioError('owner_login_required',error.status);throw error;}
      if(session?.identity?.email!==cfg.owner||!/^[a-f0-9]{64}$/.test(session?.csrf_token||''))throw new StudioError('owner_login_required',403);
      if(ASSETS.has(url.pathname)){
        if(request.method!=='GET'||url.search||!env.ASSETS?.fetch)throw new StudioError('not_found',404);
        return protect(await env.ASSETS.fetch(request));
      }
      if(env.CONTENT_WORKBENCH_ENABLED!=='true'){
        if(request.method==='GET'&&url.pathname==='/api/studio'&&!url.search)return json({state:'disabled',briefs:[],drafts:[],capabilities:{mcp_connected:false,review_enabled:false},api_calls:0});
        throw new StudioError('workbench_disabled',503);
      }
      const service=serviceFactory(env,{connect,clock}),p={sub:cfg.owner,scopes:['studio:read','studio:write'],producer:'console'};
      let publicationEnabled=false;
      try{publicationTarget(env);publicationEnabled=true;}catch{/* Missing publication configuration leaves private drafts available. */}
      const publication=()=>{
        if(!publicationEnabled)throw new StudioError('manual_publication_disabled',403);
        return publicationFactory(env,{studio:service,connect:connect||connectDefault,clock});
      };
      // Both front ends authenticate the same configured owner. Map the verified
      // console email to the pinned Access subject, never an input-supplied ID.
      const ownerSub=env.CONTENT_MCP_OWNER_SUB;
      if(ownerSub!==undefined&&(env.CONTENT_MCP_OWNER_EMAIL!==cfg.owner||typeof ownerSub!=='string'||! /^[\x21-\x7e]{1,256}$/.test(ownerSub)))publicationEnabled=false;
      const publicationOwner={...p,sub:ownerSub||p.sub,scopes:[...p.scopes,'studio:publish']};
      if(request.method==='GET'){
        if(url.pathname==='/api/studio'&&!url.search){const result=await service.dashboard(p);return json({...result,capabilities:{...result.capabilities,manual_publication_enabled:publicationEnabled}});}
        if(url.pathname==='/api/studio/brief')return json(await service.getBrief({candidate_id:query(url,'id')},p));
        if(url.pathname==='/api/studio/draft')return json(await service.getDraftStatus({draft_id:query(url,'id')},p));
        if(url.pathname==='/api/studio/operation')return json(await service.getOperation({operation_id:query(url,'id')},p));
        if(url.pathname==='/api/studio/publication/status')return json(await publication().status({operation_id:query(url,'id')},publicationOwner));
        throw new StudioError('invalid_query');
      }
      if(request.method!=='POST'||url.search||request.headers.get('Origin')!==cfg.origin||!equal(request.headers.get('X-CSRF-Token'),session.csrf_token)||request.headers.get('Content-Type')?.split(';')[0].trim()!=='application/json'||request.headers.get('Sec-Fetch-Site')&&request.headers.get('Sec-Fetch-Site')!=='same-origin')throw new StudioError('write_verification_failed',403);
      const input=await body(request);
      if(url.pathname==='/api/studio/save')return json(await service.saveDraft(input,p));
      if(url.pathname==='/api/studio/review')return json(await service.requestReview(input,p));
      if(url.pathname==='/api/studio/publication/prepare')return json(await publication().prepare(input,publicationOwner));
      if(url.pathname==='/api/studio/publication/confirm')return json(await publication().confirm(input,publicationOwner));
      throw new StudioError('not_found',404);
    }catch(error){return json({error:error instanceof StudioError?error.code:'studio_unavailable',notice:'操作未确认时先按操作编号查询；不会自动重试。'},error instanceof StudioError?error.status:503);}
  }};
}
