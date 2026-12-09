/* Owner-only analytics. No AI, X or Buffer client or production-control writes. */
import {AnalyticsError,dashboard,parseCSV,packed,hash,xID} from './analytics-report.mjs';
const PATHS=new Set(['/analytics','/analytics.js','/analytics.css','/api/analytics','/api/analytics/import','/api/analytics/strategy']);
const LOCK=739102453;
const CSP="default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'";
function protectedResponse(response){const h=new Headers(response.headers);for(const [k,v] of Object.entries({'Cache-Control':'no-store, private, max-age=0','Pragma':'no-cache','Content-Security-Policy':CSP,'X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Strict-Transport-Security':'max-age=31536000','Permissions-Policy':'camera=(), microphone=(), geolocation=()'}))h.set(k,v);h.delete('Access-Control-Allow-Origin');return new Response(response.body,{status:response.status,headers:h});}
const json=(v,status=200)=>protectedResponse(Response.json(v,{status}));
const equal=(a,b)=>typeof a==='string'&&typeof b==='string'&&a.length===b.length&&[...a].reduce((n,c,i)=>n|(c.charCodeAt(0)^b.charCodeAt(i)),0)===0;
async function connectDefault(env){const {default:postgres}=await import('postgres');return postgres(env.HYPERDRIVE.connectionString,{max:1,fetch_types:false,prepare:true,connect_timeout:5,idle_timeout:5});}
async function transaction(env,connect,fn,write=false){let sql;try{sql=await connect(env);return await sql.begin(write?'read write':'read only',async tx=>{
  if(write)await tx`SET LOCAL ROLE xanalytics_write`;else await tx`SET LOCAL ROLE xanalytics_read`;
  await tx`SET LOCAL search_path TO xanalytics,pg_catalog`;await tx`SET LOCAL statement_timeout TO '5000ms'`;await tx`SET LOCAL lock_timeout TO '1000ms'`;
  if(write){const lock=await tx`SELECT pg_try_advisory_xact_lock(${LOCK}) AS acquired`;if(lock[0]?.acquired!==true)throw new AnalyticsError('analytics_busy',409);}
  return fn(tx);
});}finally{if(sql)try{await sql.end({timeout:2});}catch{/* No retry after a confirmed or uncertain commit. */}}}
async function body(request){const reader=request.body?.getReader();if(!reader)throw new AnalyticsError('json_required');let size=0,parts=[];try{for(;;){const {done,value}=await reader.read();if(done)break;size+=value.length;if(size>2100000){await reader.cancel();throw new AnalyticsError('body_too_large');}parts.push(value);}}finally{reader.releaseLock();}const bytes=new Uint8Array(size);let pos=0;for(const p of parts){bytes.set(p,pos);pos+=p.length;}try{return JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(bytes));}catch{throw new AnalyticsError('invalid_json');}}
function settings(env){
  try{const team=new URL(env.TEAM_DOMAIN),origin=new URL(env.CONSOLE_ORIGIN);
    if(team.origin!==env.TEAM_DOMAIN||team.protocol!=='https:'||!/^[a-z0-9-]+\.cloudflareaccess\.com$/.test(team.hostname)||origin.origin!==env.CONSOLE_ORIGIN||origin.protocol!=='https:'||origin.username||origin.password||origin.port||typeof env.OWNER_EMAIL!=='string'||!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(env.OWNER_EMAIL)||!/^[A-Za-z0-9_-]{16,256}$/.test(env.POLICY_AUD||'')||env.HYPERDRIVE_CACHE_DISABLED!=='true'||typeof env.HYPERDRIVE?.connectionString!=='string')throw Error();
    return {team:team.origin,origin:origin.origin,owner:env.OWNER_EMAIL.toLowerCase(),aud:env.POLICY_AUD};
  }catch{throw new AnalyticsError('console_configuration_unavailable',503);}
}
export async function importRows(tx,rows,kind,account,apply){
  const staged=new Map();
  for(const row of rows){
    if(row.account_id!==account)throw new AnalyticsError('csv_wrong_account');
    const key=kind==='posts'?packed([row.post_id,row.source_updated_at]):packed([account,row.day]),value=await hash(packed(row.metrics));
    if(staged.has(key)&&staged.get(key).value!==value)throw new AnalyticsError('csv_duplicate_conflict');staged.set(key,{row,value});
  }
  for(const {row,value} of staged.values()){
    let old;
    if(kind==='posts'){
      const p=(await tx`SELECT account_id,x_id,published_at FROM analytics_posts WHERE id=${row.post_id}`)[0];
      if(!p||p.account_id!==account||p.x_id!==row.x_id||row.source_updated_at<p.published_at)throw new AnalyticsError('csv_post_identity_not_registered');
      old=await tx`SELECT payload_hash FROM analytics_snapshots WHERE post_id=${row.post_id} AND provider='csv' AND source_updated_at=${row.source_updated_at}`;
    }else old=await tx`SELECT payload_hash FROM analytics_account_days WHERE account_id=${account} AND provider='csv' AND day=${row.day}`;
    if(old[0]&&old[0].payload_hash!==value)throw new AnalyticsError('immutable_csv_conflict',409);
  }
  if(apply)for(const {row,value} of staged.values()){
    if(kind==='posts'){
      const id=await hash(packed([row.post_id,'csv',row.source_updated_at]));
      await tx`INSERT INTO analytics_snapshots(id,post_id,provider,observed_at,source_updated_at,metrics_json,payload_hash)
        VALUES(${id},${row.post_id},'csv',${row.observed_at},${row.source_updated_at},${packed(row.metrics)},${value}) ON CONFLICT DO NOTHING`;
      await tx`UPDATE analytics_checkpoints SET status='complete',snapshot_id=${id} WHERE post_id=${row.post_id} AND provider='csv' AND status IN ('pending','waiting','reserved') AND due_at<=${row.source_updated_at} AND deadline>=${row.source_updated_at}`;
    }else await tx`INSERT INTO analytics_account_days(account_id,provider,day,observed_at,metrics_json,payload_hash)
      VALUES(${account},'csv',${row.day},${row.observed_at},${packed(row.metrics)},${value}) ON CONFLICT DO NOTHING`;
  }
  return {mode:apply?'imported':'preview',unique_rows:staged.size,input_rows:rows.length,api_calls:0,provenance:'owner_supplied_export_not_api_verified'};
}
export function createAnalyticsConsole({base,authenticate,connect=connectDefault,clock=Date.now}){
  if(!base?.fetch||typeof authenticate!=='function')throw Error('explicit_base_and_authentication_required');
  return {async fetch(request,env,ctx){
    const url=new URL(request.url);if(!PATHS.has(url.pathname))return base.fetch(request,env,ctx);
    try{
      const cfg=settings(env);if(url.origin!==cfg.origin)throw new AnalyticsError('origin_mismatch',403);
      const session=await authenticate(request,cfg);
      if(session?.identity?.email!==cfg.owner||!/^[a-f0-9]{64}$/.test(session?.csrf_token||''))throw new AnalyticsError('owner_login_required',403);
      if(request.method==='GET'&&['/analytics','/analytics.js','/analytics.css'].includes(url.pathname)){
        if(url.search||!env.ASSETS?.fetch)throw new AnalyticsError('asset_unavailable',404);
        return protectedResponse(await env.ASSETS.fetch(request));
      }
      const account=env.ANALYTICS_ACCOUNT_ID;
      if(!xID(account))return json({state:'not_configured',notice:'流量分析待配置本人账号；没有启动采集或 AI。',api_calls:0});
      if(request.method==='GET'&&url.pathname==='/api/analytics'){
        const allowed=['provider','hours','days'];if([...url.searchParams.keys()].some(k=>!allowed.includes(k)||url.searchParams.getAll(k).length!==1))throw new AnalyticsError('query_invalid');
        const filters={provider:url.searchParams.get('provider')||'buffer',hours:Number(url.searchParams.get('hours')||24),days:Number(url.searchParams.get('days')||28)};
        if(!['buffer','x_official','csv'].includes(filters.provider)||![24,72,168].includes(filters.hours)||!Number.isInteger(filters.days)||filters.days<7||filters.days>90)throw new AnalyticsError('query_invalid');
        return json(await transaction(env,connect,async tx=>{
          const ready=await tx`SELECT to_regclass('xanalytics.analytics_meta') AS installed`;if(!ready[0]?.installed)return {state:'not_installed',api_calls:0};
          const meta=await tx`SELECT version FROM analytics_meta`;if(meta.length!==1||meta[0].version!==1)throw new AnalyticsError('schema_version_unavailable',503);
          const cutoff=new Date(clock()-filters.days*86400000).toISOString().replace('Z','000+00:00');
          const posts=await tx`SELECT * FROM analytics_posts WHERE account_id=${account} AND published_at>=${cutoff} ORDER BY published_at,id LIMIT 2001`;
          const labels=await tx`SELECT DISTINCT ON (l.post_id) l.post_id,l.content_type,l.topic,l.label_basis FROM analytics_post_labels l JOIN analytics_posts p ON p.id=l.post_id WHERE p.account_id=${account} AND p.published_at>=${cutoff} AND l.created_at<=${new Date(clock()).toISOString().replace('Z','000+00:00')} ORDER BY l.post_id,l.created_at DESC,l.id DESC LIMIT 2001`;
          const labeled=posts.map(p=>{const label=labels.find(l=>l.post_id===p.id);return {...p,...label,analytics_label_applied:Boolean(label)};});
          const snapshots=await tx`SELECT s.* FROM analytics_snapshots s JOIN analytics_posts p ON p.id=s.post_id WHERE p.account_id=${account} AND s.provider=${filters.provider} AND p.published_at>=${cutoff} ORDER BY s.source_updated_at,s.id LIMIT 8001`;
          if(posts.length>2000||snapshots.length>8000)throw new AnalyticsError('analysis_page_limit',409);
          const daily=await tx`SELECT * FROM analytics_account_days WHERE account_id=${account} AND day>=${cutoff.slice(0,10)} ORDER BY day LIMIT 91`;
          const ops=await tx`SELECT provider,status,COUNT(*)::integer AS requests,COUNT(actual_usd)::integer AS settled_requests,SUM(reserved_usd) AS reserved_usd,SUM(actual_usd) AS actual_usd,MAX(created_at) AS last_requested_at,MAX(finished_at) AS last_finished_at FROM analytics_operations WHERE account_id=${account} AND created_at>=${cutoff} GROUP BY provider,status`;
          const checkpoints=await tx`SELECT CASE WHEN c.status IN ('pending','waiting') AND c.deadline<${new Date(clock()).toISOString().replace('Z','000+00:00')} THEN 'missed' ELSE c.status END AS status,COUNT(*)::integer AS count FROM analytics_checkpoints c JOIN analytics_posts p ON p.id=c.post_id WHERE p.account_id=${account} AND c.provider=${filters.provider} GROUP BY 1`;
          const reports=await tx`SELECT id,week_start,created_at,report_json,ai_status,ai_json FROM analytics_reports WHERE account_id=${account} ORDER BY created_at DESC,id DESC LIMIT 12`;
          const strategies=await tx`SELECT id,parent_id,created_at,proposal_json,status,approved_at,approval_ref,expires_at FROM analytics_strategies WHERE account_id=${account} ORDER BY created_at DESC LIMIT 20`;
          return {state:'ready',account_id:account,observed_at:new Date(clock()).toISOString(),report:dashboard(labeled,snapshots,daily,clock(),filters),operations:ops,checkpoints,reports,strategies,
            capabilities:{buffer:ops.some(o=>o.provider==='buffer'&&o.status==='success')?'已有官方读取记录；字段覆盖与指标更新时间逐帖显示，不能推断所有指标可用':'适配器已开发；个人密钥 insightsRead 和本账号实际返回尚待验证，约每日刷新',x_official:ops.some(o=>o.provider==='x_official'&&o.status==='success')?'已有官方读取记录；非公开指标仍需单独授权，不代表全部权限可用':'仅官方 API；新授权与付费额度需另行批准，未接通',csv:'本人导出的数据；保留来源标记，不等同接口核实',profile_visits:'账号每日主页访问仅来自 CSV；单帖主页点击按帖子指标计算，二者不混用',follows:'仅导入明确归因到单帖的 CSV 新增关注；账号净增关注独立展示，不分摊给帖子',adaptive_strategy:'显示服务器已保存的固定 72 小时评估；项目介绍按内容类别计数，原生引用单独记录形式。页面筛选不会重算或应用动态配比'},api_calls:0};
        }));
      }
      if(request.method!=='POST'||url.search||request.headers.get('Origin')!==cfg.origin||!equal(request.headers.get('X-CSRF-Token'),session.csrf_token)||request.headers.get('Content-Type')?.split(';')[0]!=='application/json'||request.headers.get('Sec-Fetch-Site')&&request.headers.get('Sec-Fetch-Site')!=='same-origin')throw new AnalyticsError('write_verification_failed',403);
      const payload=await body(request);
      if(url.pathname==='/api/analytics/import'){
        if(!payload||Object.keys(payload).sort().join(',')!=='apply,csv,kind'||typeof payload.apply!=='boolean')throw new AnalyticsError('import_payload_invalid');
        const rows=parseCSV(payload.csv,payload.kind,clock());return json(await transaction(env,connect,tx=>importRows(tx,rows,payload.kind,account,payload.apply),payload.apply));
      }
      if(url.pathname==='/api/analytics/strategy'){
        if(!payload||Object.keys(payload).sort().join(',')!=='action,id'||!['approve','revoke'].includes(payload.action)||!/^[a-f0-9]{64}$/.test(payload.id))throw new AnalyticsError('strategy_payload_invalid');
        return json(await transaction(env,connect,async tx=>{
          const row=(await tx`SELECT * FROM analytics_strategies WHERE id=${payload.id} AND account_id=${account} FOR UPDATE`)[0];
          const target=payload.action==='approve'?'approved':'revoked';
          if(!row||row.status!==(payload.action==='approve'?'proposed':'approved'))throw new AnalyticsError('strategy_changed_refresh',409);
          const at=new Date(clock()).toISOString().replace('Z','000+00:00'),until=new Date(clock()+7*86400000).toISOString().replace('Z','000+00:00');
          const approval='owner-console:'+payload.id.slice(0,16)+':'+payload.action;
          if(payload.action==='approve')await tx`UPDATE analytics_strategies SET status='approved',approved_at=${at},approval_ref=${approval},expires_at=${until} WHERE id=${row.id}`;
          else await tx`UPDATE analytics_strategies SET status='revoked' WHERE id=${row.id}`;
          await tx`INSERT INTO analytics_strategy_events(id,strategy_id,created_at,action,approval_ref) VALUES(${crypto.randomUUID()},${row.id},${at},${payload.action},${approval})`;
          return {status:target,production_changed:false,notice:'仅更新隔离试验资格；生产提示词、排期和账号设置未修改。'};
        },true));
      }
      throw new AnalyticsError('not_found',404);
    }catch(error){return json({error:error instanceof AnalyticsError?error.code:'analytics_unavailable',notice:'暂时无法读取或确认操作，请刷新核对；不会自动重试。'},error instanceof AnalyticsError?error.status:503);}
  }};
}
