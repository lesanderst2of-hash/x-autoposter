/* Shared private content workbench. No model, collection, or publication client. */
import {publicationReceipt} from './studio-publication-receipt.mjs';
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const HASH = /^[0-9a-f]{64}$/;
const STATES = new Set(['editing','queued','auditing','approved','rejected','expired','unknown']);
const LOCK = 739102459;
const CHAT_MODE = 'manual_chat_sources_v1';
const READ_WINDOW = 50;
const TYPES = new Set(['ai_news','hot_take','tool_review','project_intro','life_discussion']);
const encoder = new TextEncoder();
export class StudioError extends Error {
  constructor(code, status = 400) { super(code); this.code = code; this.status = status; }
}
export function exact(value, keys) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    && Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value,k));
}
export function uuid(value) { if (typeof value !== 'string' || !UUID.test(value)) throw new StudioError('invalid_id'); return value; }
export async function sha(value) {
  return [...new Uint8Array(await crypto.subtle.digest('SHA-256',encoder.encode(value)))].map(v=>v.toString(16).padStart(2,'0')).join('');
}
const sensitive = value => /(?:sk-(?:proj-)?[A-Za-z0-9_-]{16,}|cfat_[A-Za-z0-9_-]{12,}|Bearer\s+\S+|postgres(?:ql)?:\/\/|(?:password|access_token|auth_token|api_key|secret)\s*[:=]\s*\S+)/i.test(value);
function text(value, max, empty = false) {
  if (typeof value !== 'string' || value.length > max || (!empty && !value.trim()) || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value) || sensitive(value)) throw new StudioError('invalid_content');
  return value;
}
function parse(value, max = 1000000) {
  if (typeof value !== 'string' || value.length > max || sensitive(value)) throw new StudioError('stored_content_invalid',503);
  try { return JSON.parse(value); } catch { throw new StudioError('stored_content_invalid',503); }
}
function when(value) {
  if (typeof value !== 'string' || !Number.isFinite(Date.parse(value))) throw new StudioError('stored_time_invalid',503);
  return value;
}
function publicURL(value) {
  text(value,4096);
  let url; try { url = new URL(value); } catch { throw new StudioError('source_unavailable',409); }
  if (url.protocol !== 'https:' || url.username || url.password || url.port && url.port !== '443'
      || !url.hostname.includes('.') || /(?:^|\.)(?:localhost|local|internal)$/.test(url.hostname)
      || /^[\d.:\[\]]+$/.test(url.hostname) || [...url.searchParams.keys()].some(k=>/token|secret|password|signature|api.?key/i.test(k))) throw new StudioError('source_unavailable',409);
  return value;
}
function consoleLink(env,id) {
  try { const u=new URL(env.CONSOLE_ORIGIN);if(u.protocol!=='https:'||u.origin!==env.CONSOLE_ORIGIN||u.username||u.password||u.port)return null;return u.origin+'/studio#draft='+encodeURIComponent(id); }
  catch { return null; }
}
export function validateClaims(claims) {
  if (!Array.isArray(claims) || claims.length > 64) throw new StudioError('invalid_claims');
  return claims.map(c=>{
    if (!exact(c,['statement','source_id','quote'])) throw new StudioError('invalid_claims');
    return {statement:text(c.statement,4000),source_id:text(c.source_id,256),quote:text(c.quote,4000)};
  });
}
export function isChatPack(raw) { return raw?.content_strategy?.mode===CHAT_MODE; }
export function validateSelection(value,news) {
  if(!exact(value,['title','content_type','news_ids','reason'])||!TYPES.has(value.content_type)
      ||!Array.isArray(value.news_ids)||value.news_ids.length<1||value.news_ids.length>5
      ||value.news_ids.some(id=>typeof id!=='string'||!news.some(n=>n.id===id))
      ||new Set(value.news_ids).size!==value.news_ids.length)throw new StudioError('manual_selection_invalid');
  return {title:text(value.title,500),content_type:value.content_type,news_ids:[...value.news_ids],reason:text(value.reason,2000)};
}
function checkChatPack(raw) {
  const c=raw.cluster;
  if(!exact(raw.content_strategy,['mode','eligibility','api_rank'])||raw.content_strategy.eligibility!=='source_only'
      ||raw.content_strategy.api_rank!=='not_requested'||!exact(c,['key','label','content_type','news_ids'])
      ||c.content_type!=='manual_selection'||typeof c.key!=='string'||!c.key.startsWith('manual_sources:')
      ||raw.news.length>5||!Array.isArray(c.news_ids)||JSON.stringify(c.news_ids)!==JSON.stringify(raw.news.map(n=>n.id))
      ||new Set(c.news_ids).size!==c.news_ids.length)throw new StudioError('source_integrity_failed',409);
}
function principal(p, write=false) {
  if (!p || typeof p.sub !== 'string' || !p.sub || !Array.isArray(p.scopes) || !p.scopes.includes('studio:read') || write && !p.scopes.includes('studio:write')) throw new StudioError('scope_required',403);
  if (write && !['chatgpt','console'].includes(p.producer)) throw new StudioError('producer_required',403);
}
export async function connectDefault(env) {
  const {default:postgres} = await import('postgres');
  return postgres(env.HYPERDRIVE.connectionString,{max:1,fetch_types:false,prepare:true,connect_timeout:5,idle_timeout:5});
}
export function createStudioService(env,{connect=connectDefault,clock=Date.now}={}) {
  const at = () => new Date(clock()).toISOString().replace('Z','000+00:00');
  function enabled() {
    if (env.CONTENT_WORKBENCH_ENABLED !== 'true') throw new StudioError('workbench_disabled',503);
    if (env.HYPERDRIVE_CACHE_DISABLED !== 'true' || typeof env.HYPERDRIVE?.connectionString !== 'string') throw new StudioError('workbench_not_configured',503);
  }
  async function transaction(fn, write=false) {
    enabled(); let sql;
    try {
      sql=await connect(env);
      return await sql.begin(write?'read write':'read only',async tx=>{
        if (write) await tx`SET LOCAL ROLE xstudio_editor`; else await tx`SET LOCAL ROLE xstudio_reader`;
        await tx`SET LOCAL search_path TO xstudio,pg_catalog`;
        await tx`SET LOCAL statement_timeout TO '5000ms'`;
        await tx`SET LOCAL lock_timeout TO '1000ms'`;
        if (write) {
          const lock=await tx`SELECT pg_try_advisory_xact_lock(${LOCK}) AS acquired`;
          if (lock[0]?.acquired!==true) throw new StudioError('workbench_busy',409);
        }
        return fn(tx);
      });
    } finally { if(sql)try{await sql.end({timeout:2});}catch{/* Never retry a write or obscure its receipt. */} }
  }
  async function checkedBrief(row) {
    if(!row)throw new StudioError('brief_not_found',404);
    if(row.version!==1 || !HASH.test(row.policy_hash||'') || !HASH.test(row.source_digest||'') || await sha(row.brief_json)!==row.source_digest)throw new StudioError('source_integrity_failed',409);
    const raw=parse(row.brief_json);
    if(raw.version!==1 || raw.policy_hash!==row.policy_hash || !Array.isArray(raw.news) || !raw.news.length || raw.news.length>50 || !raw.cluster || raw.cluster.content_type!==row.content_type)throw new StudioError('source_integrity_failed',409);
    if(row.content_type==='manual_selection'&&!isChatPack(raw))throw new StudioError('source_integrity_failed',409);
    if(isChatPack(raw)){if(raw.source_job_id!==row.source_job_id)throw new StudioError('source_integrity_failed',409);checkChatPack(raw);}
    return {row,raw};
  }
  async function briefRow(tx,id) {
    return checkedBrief((await tx`SELECT * FROM studio_briefs WHERE id=${uuid(id)}`)[0]);
  }
  function briefDTO({row,raw}) {
    return {id:uuid(row.id),title:text(row.title,2000),content_type:text(row.content_type,100),policy_hash:row.policy_hash,source_digest:row.source_digest,
      selection_mode:isChatPack(raw)?'manual_chat':'ranked_legacy',api_rank:isChatPack(raw)?'not_requested':'legacy_record',
      created_at:when(row.created_at),expires_at:when(row.expires_at),expired:Date.parse(row.expires_at)<=clock(),
      writing_instructions:text(raw.writing_instructions,30000,true),
      sources:raw.news.map(n=>({id:text(n.id,256),title:text(n.title,4000,true),text:text(n.summary,60000,true),url:publicURL(n.url),publisher:text(n.publisher||'',1000,true),published_at:when(n.published_at),trust:typeof n.trust==='number'?n.trust:null,primary_source:n.primary_source===1||n.primary_source===true}))};
  }
  function currentBrief(brief) {
    if(Date.parse(when(brief.row.expires_at))<=clock())throw new StudioError('source_expired',409);
  }
  async function draftDTO(tx,row,providedRevision=null,providedPublication=undefined) {
    if(!row || row.version!==1 || !STATES.has(row.status) || !Number.isSafeInteger(row.current_revision) || row.current_revision<1)throw new StudioError('draft_not_found',404);
    const rev=providedRevision||(await tx`SELECT * FROM studio_revisions WHERE draft_id=${row.id} AND version=${row.current_revision}`)[0];
    if(!rev || await sha(rev.body)!==rev.content_hash)throw new StudioError('draft_integrity_failed',409);
    const result={id:uuid(row.id),brief_id:uuid(row.brief_id),text:text(rev.body,20000),claims:validateClaims(parse(rev.claims_json)),revision:row.current_revision,status:row.status,
      producer:['console','chatgpt'].includes(rev.producer)?rev.producer:'unknown',created_at:when(row.created_at),updated_at:when(row.updated_at),
      rejection_code:typeof row.rejection_code==='string'&&/^[a-z0-9_]{1,100}$/.test(row.rejection_code)?row.rejection_code:null,
      approval_post_id:row.approval_post_id?uuid(row.approval_post_id):null,audit_usage_id:row.audit_usage_id?uuid(row.audit_usage_id):null,chat_usage_usd:null,console_url:consoleLink(env,row.id)};
    if(env.CONTENT_MANUAL_PUBLICATION_ENABLED==='true'){
      // An explicitly supplied null is a checked absence from the bounded list
      // query. Other callers retain the existing per-draft receipt lookup.
      const requests=providedPublication===undefined
        ?await tx`SELECT id,revision,status,payload_json,result_json,updated_at FROM studio_publications WHERE draft_id=${row.id} AND revision=${row.current_revision} ORDER BY created_at DESC,id LIMIT 1`
        :providedPublication===null?[]:[providedPublication];
      if(requests[0]){
        const r=requests[0],checked=publicationReceipt(r),status=checked.result;
        result.review_mode='owner_manual';
        result.publication={id:uuid(r.id),revision:r.revision,state:r.status,status:typeof status.status==='string'?status.status:r.status,
          due_at:status.due_at||null,x_url:status.x_url||null,delivery_verified:checked.published,updated_at:when(r.updated_at)};
      }
    }
    return result;
  }
  async function operation(tx,id,requestHash=null) {
    const row=(await tx`SELECT * FROM studio_operations WHERE id=${uuid(id)}`)[0];
    if(!row)return null;
    if(requestHash && row.request_hash!==requestHash)throw new StudioError('operation_conflict',409);
    if(row.status!=='complete')throw new StudioError('operation_unconfirmed',409);
    const response=parse(row.response_json);
    return {id:row.id,kind:row.kind,status:row.status,response};
  }
  async function receipt(tx,id,kind,draftId,requestHash,response) {
    const now=at();
    await tx`INSERT INTO studio_operations(id,kind,draft_id,request_hash,status,response_json,created_at,updated_at) VALUES(${id},${kind},${draftId},${requestHash},'complete',${JSON.stringify(response)},${now},${now})`;
    return response;
  }
  function candidateSummary(brief) {
    return {id:brief.id,title:brief.title,content_type:brief.content_type,selection_mode:brief.selection_mode,
      api_rank:brief.api_rank,created_at:brief.created_at,expires_at:brief.expires_at,source_count:brief.sources.length,
      source_preview:brief.sources.slice(0,3).map(s=>({title:s.title,publisher:s.publisher,url:s.url})),
      source_preview_truncated:brief.sources.length>3};
  }
  function continuation(brief,draft,p) {
    const blocked=brief.expired?'source_expired':draft&&(!['editing','queued','rejected'].includes(draft.status)||draft.approval_post_id)?'draft_locked':!p.scopes.includes('studio:write')?'read_only':null;
    return {state:blocked||(draft?'continue_draft':'new_draft'),can_save:blocked===null,
      save_context:blocked?null:{brief_id:brief.id,draft_id:draft?.id??null,expected_revision:draft?.revision??0,selection_required:brief.selection_mode==='manual_chat'},
      next_tool:blocked==='source_expired'?'list_candidates':blocked?null:'save_draft_revision',
      console_url:draft?.console_url??null,
      note:blocked==='source_expired'?'素材已过期，旧稿仍可查看；请换用新鲜资料。':blocked==='draft_locked'?'当前草稿已锁定，只能查看；不能覆盖或另建同素材草稿。':blocked==='read_only'?'当前连接只能读取，不能保存。':draft?'基于这条草稿的当前全文修改；保存时沿用草稿编号与预期版本。':'尚无对应草稿；确认正文后可保存首版。',
    };
  }
  async function draftDetail(tx,row,p,checked=null,includeHistory=true) {
    const draft=await draftDTO(tx,row);
    checked=checked||await briefRow(tx,row.brief_id);
    if(draft.brief_id!==checked.row.id)throw new StudioError('draft_integrity_failed',409);
    const brief=briefDTO(checked),revisions=[];
    if(includeHistory) {
      const history=await tx`SELECT * FROM studio_revisions WHERE draft_id=${draft.id} ORDER BY version DESC LIMIT 30`;
      for(const r of history) {
        if(await sha(r.body)!==r.content_hash)throw new StudioError('draft_integrity_failed',409);
        revisions.push({revision:r.version,text:text(r.body,20000),claims:validateClaims(parse(r.claims_json)),producer:r.producer,created_at:when(r.created_at)});
      }
    }
    if(brief.expired&&!['approved','unknown','auditing'].includes(draft.status))draft.status='expired';
    let selection=null;
    if(isChatPack(checked.raw)) {
      const ops=await tx`SELECT response_json FROM studio_operations WHERE draft_id=${draft.id} AND status='complete' AND kind IN ('create','revise') ORDER BY created_at DESC,id LIMIT 30`;
      for(const op of ops) {
        const r=parse(op.response_json);
        if((r.draft?.revision??r.revision)!==draft.revision)continue;
        if((r.draft?.id??r.draft_id)!==draft.id||(r.draft?.brief_id??r.brief_id)!==draft.brief_id)throw new StudioError('manual_selection_receipt_mismatch',409);
        selection=validateSelection(r.selection,checked.raw.news);break;
      }
      if(!selection)throw new StudioError('manual_selection_receipt_missing',409);
    }
    return {draft,brief,revisions,...(selection?{selection,selection_origin:'owner_chat_import'}:{}),continuation:continuation(brief,draft,p)};
  }
  async function recentDrafts(tx,p,full=false) {
    // The existing reader role can inspect briefs, revisions and current request
    // receipts. This is a bounded workbench view, never a production health query.
    const rows=env.CONTENT_MANUAL_PUBLICATION_ENABLED==='true'
      ?await tx`SELECT d.*,r.body,r.claims_json,r.content_hash,r.producer,row_to_json(b) AS brief_row,s.selection_receipt,row_to_json(p) AS publication_row FROM studio_drafts d LEFT JOIN studio_revisions r ON r.draft_id=d.id AND r.version=d.current_revision LEFT JOIN studio_briefs b ON b.id=d.brief_id LEFT JOIN LATERAL (SELECT response_json AS selection_receipt FROM studio_operations WHERE draft_id=d.id AND status='complete' AND kind IN ('create','revise') AND COALESCE(response_json::jsonb #>> '{draft,revision}',response_json::jsonb->>'revision')=d.current_revision::text ORDER BY created_at DESC,id LIMIT 1) s ON b.content_type='manual_selection' LEFT JOIN LATERAL (SELECT id,revision,status,payload_json,result_json,updated_at FROM studio_publications WHERE draft_id=d.id AND revision=d.current_revision ORDER BY created_at DESC,id LIMIT 1) p ON true ORDER BY d.updated_at DESC,d.id LIMIT ${READ_WINDOW+1}`
      :await tx`SELECT d.*,r.body,r.claims_json,r.content_hash,r.producer,row_to_json(b) AS brief_row,s.selection_receipt FROM studio_drafts d LEFT JOIN studio_revisions r ON r.draft_id=d.id AND r.version=d.current_revision LEFT JOIN studio_briefs b ON b.id=d.brief_id LEFT JOIN LATERAL (SELECT response_json AS selection_receipt FROM studio_operations WHERE draft_id=d.id AND status='complete' AND kind IN ('create','revise') AND COALESCE(response_json::jsonb #>> '{draft,revision}',response_json::jsonb->>'revision')=d.current_revision::text ORDER BY created_at DESC,id LIMIT 1) s ON b.content_type='manual_selection' ORDER BY d.updated_at DESC,d.id LIMIT ${READ_WINDOW+1}`;
    const drafts=[];
    for(const row of rows.slice(0,READ_WINDOW)) {
      const draft=await draftDTO(tx,row,row,row.publication_row??null),checked=await checkedBrief(row.brief_row),brief=briefDTO(checked);
      let selection=null;
      if(isChatPack(checked.raw)) {
        // SQL selects one exact current-revision receipt. Corrupt JSON fails
        // that read closed; application checks still bind it to this draft and
        // brief rather than trusting a matching revision alone.
        if(typeof row.selection_receipt!=='string')throw new StudioError('manual_selection_receipt_missing',409);
        const receipt=parse(row.selection_receipt);
        if((receipt?.draft?.revision??receipt?.revision)!==draft.revision
            ||(receipt?.draft?.id??receipt?.draft_id)!==draft.id
            ||(receipt?.draft?.brief_id??receipt?.brief_id)!==draft.brief_id)throw new StudioError('manual_selection_receipt_mismatch',409);
        selection=validateSelection(receipt.selection,checked.raw.news);
      }
      const status=brief.expired&&!['approved','unknown','auditing'].includes(draft.status)?'expired':draft.status;
      const locked=!['editing','queued','rejected'].includes(draft.status)||Boolean(draft.approval_post_id);
      const edit_blocked_reason=brief.expired?'source_expired':locked?'draft_locked':!p.scopes.includes('studio:write')?'read_only':null;
      const publication=draft.publication?{
        id:draft.publication.id,revision:draft.publication.revision,
        state:/^(requested|ready|rejected|expired|unknown)$/.test(draft.publication.state)?draft.publication.state:'unknown',
        status:/^(requested|ready|rejected|expired|unknown|queued|sending|uncertain|published|awaiting_delivery_receipt|failed|skipped|deferred)$/.test(draft.publication.status)?draft.publication.status:'unknown',
        due_at:draft.publication.due_at===null?null:when(draft.publication.due_at),
        x_url:draft.publication.delivery_verified?draft.publication.x_url:null,
        delivery_verified:draft.publication.delivery_verified,updated_at:draft.publication.updated_at,
      }:null;
      const summary={id:draft.id,brief_id:draft.brief_id,revision:draft.revision,status,stored_status:draft.status,
        title:selection?.title??brief.title,content_type:selection?.content_type??brief.content_type,brief_title:brief.title,brief_content_type:brief.content_type,selection_mode:brief.selection_mode,
        text_preview:Array.from(draft.text).slice(0,240).join(''),text_truncated:Array.from(draft.text).length>240,
        created_at:draft.created_at,updated_at:draft.updated_at,brief_expires_at:brief.expires_at,source_expired:brief.expired,
        can_edit:edit_blocked_reason===null,edit_blocked_reason,console_url:draft.console_url,publication,
        publication_lookup:env.CONTENT_MANUAL_PUBLICATION_ENABLED==='true'?(publication?'current_revision':'none_for_current_revision'):'disabled',
        // Full text is used only for local filtering and is removed before return.
        search_text:((selection?.title??'')+'\n'+brief.title+'\n'+draft.text).toLocaleLowerCase(),
      };
      drafts.push(full?{...draft,status,title:summary.title,content_type:summary.content_type,
        can_edit:summary.can_edit,edit_blocked_reason,source_expired:brief.expired,
        ...(selection?{selection,selection_origin:'owner_chat_import'}:{})}:summary);
    }
    return {drafts,has_more:rows.length>READ_WINDOW};
  }
  function cleanSummary(draft) {const {search_text,...summary}=draft;return summary;}
  return {
    async workbenchOverview(input={},p) {
      principal(p);if(!exact(input,[]))throw new StudioError('invalid_overview_payload');
      return transaction(async tx=>{
        const rows=await tx`SELECT * FROM studio_briefs WHERE expires_at>${at()} ORDER BY created_at DESC,id LIMIT ${READ_WINDOW+1}`;
        const candidates=[];
        for(const row of rows.slice(0,READ_WINDOW))candidates.push(candidateSummary(briefDTO(await checkedBrief(row))));
        const window=await recentDrafts(tx,p),by_status=Object.fromEntries([...STATES].map(s=>[s,0]));
        for(const draft of window.drafts)by_status[draft.status]++;
        return {observed_at:at(),scope:'private_workbench_recent_window',read_status:'ok',
          candidates:{items:candidates.slice(0,5),observed_count:candidates.length,has_more:rows.length>READ_WINDOW,total_count:rows.length>READ_WINDOW?null:candidates.length},
          drafts:{items:window.drafts.slice(0,5).map(cleanSummary),observed_count:window.drafts.length,has_more:window.has_more,
            total_count:window.has_more?null:window.drafts.length,counts_by_status:by_status},
          window:{limit:READ_WINDOW,drafts_order:'updated_at_desc',candidates_order:'created_at_desc',returned_per_list:5,counts_scope:'observed_window_only'},
          production:{posting_paused:null,comment_paused:null,daily_target:null,budget:null,scheduler:null,reason:'outside_studio_read_scope'},
          capabilities:{read_materials:true,save_drafts:p.scopes.includes('studio:write'),publication_permission:'not_checked'},model_api_calls:0};
      });
    },
    async findDrafts(input={},p) {
      principal(p);
      if(!input||typeof input!=='object'||Array.isArray(input)||Object.keys(input).some(k=>!['query','status','limit'].includes(k)))throw new StudioError('invalid_draft_search');
      const {query='',status='all',limit=10}=input;
      text(query,200,true);if(status!=='all'&&!STATES.has(status))throw new StudioError('invalid_draft_status');
      if(!Number.isInteger(limit)||limit<1||limit>20)throw new StudioError('invalid_limit');
      return transaction(async tx=>{
        const window=await recentDrafts(tx,p),needle=query.trim().toLocaleLowerCase();
        const matches=window.drafts.filter(d=>(status==='all'||d.status===status)&&(!needle||d.search_text.includes(needle)));
        return {drafts:matches.slice(0,limit).map(cleanSummary),observed_at:at(),query,status,
          window:{limit:READ_WINDOW,scanned_count:window.drafts.length,has_older_drafts:window.has_more,order:'updated_at_desc',search_fields:['selection_title','brief_title','draft_text'],match_mode:'literal_contains'},
          matched_in_window:matches.length,more_matches_in_window:matches.length>limit,total_matches:window.has_more?null:matches.length};
      });
    },
    async listCandidates(input={},p) {
      principal(p);
      if(!input||typeof input!=='object'||Array.isArray(input)||Object.keys(input).some(k=>!['query','limit'].includes(k)))throw new StudioError('invalid_candidate_search');
      const {limit=50,query=''}=input;
      text(query,200,true);if(!Number.isInteger(limit)||limit<1||limit>50)throw new StudioError('invalid_limit');
      return transaction(async tx=>{
        const rows=await tx`SELECT * FROM studio_briefs WHERE expires_at>${at()} ORDER BY created_at DESC,id LIMIT ${READ_WINDOW+1}`;
        const matches=[],needle=query.trim().toLocaleLowerCase();
        for(const row of rows.slice(0,READ_WINDOW)) {
          const b=briefDTO(await checkedBrief(row));
          if(!needle||[b.title,...b.sources.flatMap(s=>[s.title,s.text,s.publisher])].join('\n').toLocaleLowerCase().includes(needle))matches.push(candidateSummary(b));
        }
        return {briefs:matches.slice(0,limit),observed_at:at(),query,
          window:{limit:READ_WINDOW,scanned_count:Math.min(rows.length,READ_WINDOW),has_older_candidates:rows.length>READ_WINDOW,match_mode:'literal_contains'},
          matched_in_window:matches.length,more_matches_in_window:matches.length>limit,total_matches:rows.length>READ_WINDOW?null:matches.length,
          empty_reason:matches.length?null:rows.length?'no_match_in_recent_window':'no_fresh_materials',model_api_calls:0};
      });
    },
    async getBrief({candidate_id},p) {
      principal(p);uuid(candidate_id);
      return transaction(async tx=>{
        const checked=await briefRow(tx,candidate_id),brief=briefDTO(checked);
        const rows=await tx`SELECT * FROM studio_drafts WHERE brief_id=${candidate_id} LIMIT 2`;
        if(rows.length>1)throw new StudioError('draft_integrity_failed',409);
        return rows[0]?draftDetail(tx,rows[0],p,checked,false):{brief,draft:null,continuation:continuation(brief,null,p)};
      });
    },
    async dashboard(p) {
      principal(p);
      return transaction(async tx=>{
        const refs=await tx`SELECT * FROM studio_briefs WHERE expires_at>${at()} ORDER BY created_at DESC,id LIMIT 50`;
        const briefs=[];for(const r of refs)briefs.push(briefDTO(await checkedBrief(r)));
        const {drafts}=await recentDrafts(tx,p,true);
        const saved=await tx`SELECT created_at FROM studio_revisions WHERE producer='chatgpt' ORDER BY created_at DESC LIMIT 1`;
        const received=saved[0]?when(saved[0].created_at):null;
        return {state:'ready',briefs,drafts,observed_at:at(),capabilities:{mcp_connected:null,mcp_status:received?'draft_received':'not_verified',last_chatgpt_save_at:received,review_enabled:false,workflow:'manual_chat',audit_cost:'no_model_api'},api_calls:0};
      });
    },
    async getDraftStatus({draft_id},p) {
      principal(p);uuid(draft_id);
      return transaction(async tx=>{
        const row=(await tx`SELECT * FROM studio_drafts WHERE id=${draft_id}`)[0];
        return draftDetail(tx,row,p);
      });
    },
    async getOperation({operation_id},p) {principal(p);return transaction(async tx=>({operation:await operation(tx,operation_id)}));},
    async saveDraft(input,p) {
      principal(p,true);
      const hasSelection=Object.hasOwn(input??{},'selection');
      if(!exact(input,['operation_id','brief_id','draft_id','expected_revision','text','claims',...(hasSelection?['selection']:[])]))throw new StudioError('invalid_save_payload');
      uuid(input.operation_id);uuid(input.brief_id);if(input.draft_id!==null)uuid(input.draft_id);
      if(!Number.isSafeInteger(input.expected_revision)||input.expected_revision<0||input.expected_revision>10000)throw new StudioError('invalid_revision');
      const body=text(input.text,20000),claims=validateClaims(input.claims);
      const requestHash=await sha(JSON.stringify(['save',p.producer,input.brief_id,input.draft_id,input.expected_revision,body,claims,...(hasSelection?[input.selection]:[])]));
      return transaction(async tx=>{
        const old=await operation(tx,input.operation_id,requestHash);if(old)return old.response;
        const brief=await briefRow(tx,input.brief_id);currentBrief(brief);
        let selection=null;
        if(isChatPack(brief.raw)) {
          selection=validateSelection(input.selection,brief.raw.news);
          if(claims.some(c=>!selection.news_ids.includes(c.source_id)||c.quote.trim().length<8||!brief.raw.news.some(n=>n.id===c.source_id&&(n.title+' '+n.summary).includes(c.quote.trim()))))throw new StudioError('manual_selection_evidence_invalid',409);
        }else if(hasSelection)throw new StudioError('manual_selection_not_expected');
        if(claims.some(c=>!brief.raw.news.some(n=>n.id===c.source_id)))throw new StudioError('unknown_source',409);
        let row=(await tx`SELECT * FROM studio_drafts WHERE brief_id=${input.brief_id} FOR UPDATE`)[0];
        if(row ? row.id!==input.draft_id || row.current_revision!==input.expected_revision : input.draft_id!==null || input.expected_revision!==0)throw new StudioError('revision_conflict',409);
        if(row && (!['editing','queued','rejected'].includes(row.status)||row.approval_post_id))throw new StudioError('draft_locked',409);
        const kind=row?'revise':'create',id=row?.id||crypto.randomUUID(),version=input.expected_revision+1,now=at();
        if(!row)await tx`INSERT INTO studio_drafts(id,brief_id,version,current_revision,status,created_at,updated_at) VALUES(${id},${input.brief_id},1,${version},'editing',${now},${now})`;
        if(row)await tx`UPDATE studio_drafts SET current_revision=${version},status='editing',updated_at=${now},submitted_at=NULL,reviewed_at=NULL,audit_usage_id=NULL,rejection_code=NULL WHERE id=${id} AND current_revision=${input.expected_revision}`;
        await tx`INSERT INTO studio_revisions(draft_id,version,body,claims_json,content_hash,producer,created_at) VALUES(${id},${version},${body},${JSON.stringify(claims)},${await sha(body)},${p.producer},${now})`;
        row=(await tx`SELECT * FROM studio_drafts WHERE id=${id}`)[0];
        return receipt(tx,input.operation_id,kind,id,requestHash,{draft:await draftDTO(tx,row),operation_id:input.operation_id,...(selection?{selection,selection_origin:'owner_chat_import'}:{})});
      },true);
    },
    async requestReview(input,p) {
      principal(p,true);
      if(p.producer!=='console')throw new StudioError('console_review_required',403);
      // Chat results have no publication authority. This entrypoint cannot queue
      // the old paid audit even when a legacy review flag is accidentally true.
      throw new StudioError('manual_chat_only',409);
    },
  };
}
