/* Narrow owner approval requests. This module has no Buffer/model client. */
import {StudioError,sha,exact,uuid} from './studio-service.mjs';
import {publicationReceipt} from './studio-publication-receipt.mjs';
const canonical=value=>JSON.stringify(value,(_,v)=>v&&typeof v==='object'&&!Array.isArray(v)?Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])):v);
export const PUBLICATION_DELIVERY_MODES=Object.freeze(['random_queue','publish_now']);
const deliveryLabel=mode=>mode==='publish_now'?'立即发布':mode==='random_queue'?'随机排队':null;
function validateDeliveryMode(mode){if(!PUBLICATION_DELIVERY_MODES.includes(mode))throw new StudioError('invalid_delivery_mode');return mode;}
function storedDeliveryMode(row){
  try{const payload=JSON.parse(row.payload_json);
    if(payload.version===1&&!Object.hasOwn(payload,'delivery_mode'))return 'random_queue';
    if(payload.version===2&&PUBLICATION_DELIVERY_MODES.includes(payload.delivery_mode))return payload.delivery_mode;
  }catch{/* Malformed receipts must not invent a delivery mode. */}
  return null;
}
export function publicationTarget(env) {
  if(env.CONTENT_MANUAL_PUBLICATION_ENABLED!=='true')throw new StudioError('manual_publication_disabled',403);
  const account=env.CONTENT_MANUAL_X_ACCOUNT_ID,channel=env.CONTENT_MANUAL_BUFFER_CHANNEL;
  if(!/^[1-9][0-9]{1,29}$/.test(account||'')||! /^[a-f0-9]{24}$/.test(channel||''))throw new StudioError('manual_publication_not_configured',503);
  return {account_id:account,channel_id:channel};
}
export async function publicationPreview(data,env,until,now=Date.now(),delivery_mode='random_queue') {
  validateDeliveryMode(delivery_mode);
  const target=publicationTarget(env),{draft,brief,selection}=data;
  if(!draft||draft.status!=='editing'||draft.approval_post_id||!Number.isSafeInteger(draft.revision)||draft.revision<1
      ||typeof draft.text!=='string'||!draft.text.trim()||draft.brief_id!==brief?.id
      ||brief?.selection_mode!=='manual_chat'||brief.expired||!Array.isArray(brief.sources)
      ||!selection||!Array.isArray(selection.news_ids))throw new StudioError('manual_publication_ineligible',409);
  if(!Number.isFinite(now)||!Number.isFinite(Date.parse(brief.expires_at))||!Number.isFinite(Date.parse(until))
      ||Date.parse(until)<=now||Date.parse(until)>now+600000||Date.parse(until)>Date.parse(brief.expires_at))throw new StudioError('confirmation_expired',409);
  if(!draft.claims?.length)throw new StudioError('invalid_claims',409);
  const ids=new Set(draft.claims.map(c=>c.source_id));
  const sources=brief.sources.filter(s=>ids.has(s.id)).sort((a,b)=>Number(b.primary_source)-Number(a.primary_source)||b.trust-a.trust||a.id.localeCompare(b.id));
  if(sources.length!==ids.size||sources.some(s=>!selection.news_ids.includes(s.id)))throw new StudioError('invalid_claims',409);
  // Python's existing deterministic check must produce exactly this final text.
  // If it adds attribution or otherwise changes text, reject and show a new preview.
  const text=draft.text.trim()+'\n'+[...new Set(sources.map(s=>s.url))].join('\n');
  const payload={version:2,delivery_mode,draft_id:uuid(draft.id),revision:draft.revision,brief_id:uuid(brief.id),
    content_hash:await sha(draft.text),text,claims:draft.claims,selection,source_digest:brief.source_digest,
    policy_hash:brief.policy_hash,target,confirm_until:until,review_mode:'owner_manual'};
  return {preview:payload,preview_hash:await sha(canonical(payload)),review_mode:'owner_manual',
    delivery_mode,delivery_label:deliveryLabel(delivery_mode),
    model_scores:null,api_calls:0,publication_status:'not_requested',scheduled_at:null,
    warning:delivery_mode==='publish_now'
      ?'确认后请求中央发布器尽快发送这一版本，跳过随机时段及静默时段；仍核对暂停、审核、来源、账号和预算。受服务处理及平台响应影响，不保证立即送达；未取得 X 回执前不能称已发布。'
      :'确认后将这一版本交给现有随机排期；服务器还须核对暂停、来源、去重、每天上限和可用时段。未取得排期回执不能声称已排队，未取得 X 回执前不能称已发布。'};
}
export function createPublicationService(env,{studio,connect,clock=Date.now}) {
  function permission(p) {
    publicationTarget(env);
    if(!Array.isArray(p?.scopes)||!p.scopes.includes('studio:publish')||!p.scopes.includes('studio:read')
        ||typeof p.sub!=='string'||!p.sub)throw new StudioError('publication_scope_required',403);
  }
  async function transaction(write,fn) {
    if(env.HYPERDRIVE_CACHE_DISABLED!=='true')throw new StudioError('manual_publication_not_configured',503);
    let sql;try{sql=await connect(env);return await sql.begin(write?'read write':'read only',async tx=>{
      await tx`SET LOCAL ROLE xstudio_publication_requester`;
      await tx`SET LOCAL search_path TO xstudio,pg_catalog`;
      await tx`SET LOCAL statement_timeout TO '5000ms'`;
      await tx`SET LOCAL lock_timeout TO '1000ms'`;
      if(write){const lock=await tx`SELECT pg_try_advisory_xact_lock(739102459) AS acquired`;if(lock[0]?.acquired!==true)throw new StudioError('workbench_busy',409);}
      return fn(tx);
    });}finally{if(sql)try{await sql.end({timeout:2});}catch{/* Unknown writes are checked by operation ID. */}}
  }
  return {
    async prepare({draft_id,delivery_mode='random_queue'},p){permission(p);validateDeliveryMode(delivery_mode);const data=await studio.getDraftStatus({draft_id},p),now=clock(),expiry=Date.parse(data?.brief?.expires_at);
      if(!Number.isFinite(now)||!Number.isFinite(expiry))throw new StudioError('confirmation_expired',409);
      const until=new Date(Math.min(now+600000,expiry)).toISOString();
      return publicationPreview(data,env,until,now,delivery_mode);},
    async confirm(input,p) {
      permission(p);
      const fields=['operation_id','draft_id','expected_revision','preview_hash','confirm_until','text','account_id'];
      const legacyInput=exact(input,fields);
      if(!legacyInput&&!exact(input,[...fields,'delivery_mode']))throw new StudioError('invalid_input');
      if(!legacyInput)validateDeliveryMode(input.delivery_mode);
      uuid(input.operation_id);uuid(input.draft_id);
      return transaction(true,async tx=>{
        const old=(await tx`SELECT * FROM studio_publications WHERE id=${input.operation_id}`)[0];
        const requestHash=await sha(canonical(input));
        if(old){if(old.request_hash!==requestHash||old.owner_sub!==p.sub)throw new StudioError('operation_conflict',409);return {publication:rowDTO(old)};}
        // Existing version-one operations can still be read back idempotently.
        // Every new confirmation must explicitly bind its selected delivery mode.
        if(legacyInput)throw new StudioError('invalid_delivery_mode');
        // The same advisory transaction lock as saveDraft serializes both writes.
        // A later edit invalidates this request during worker verification.
        const locked=(await tx`SELECT current_revision,status FROM studio_drafts WHERE id=${input.draft_id}`)[0];
        if(!locked||locked.current_revision!==input.expected_revision||locked.status!=='editing')throw new StudioError('revision_conflict',409);
        const data=await studio.getDraftStatus({draft_id:input.draft_id},p);
        const checked=await publicationPreview(data,env,input.confirm_until,clock(),input.delivery_mode);
        if(checked.preview_hash!==input.preview_hash||checked.preview.text!==input.text||checked.preview.target.account_id!==input.account_id||checked.preview.revision!==input.expected_revision)throw new StudioError('publication_preview_changed',409);
        const duplicate=await tx`SELECT id FROM studio_publications WHERE draft_id=${input.draft_id} AND revision=${input.expected_revision}`;
        if(duplicate.length)throw new StudioError('publication_already_requested',409);
        const now=new Date(clock()).toISOString(),raw=canonical(checked.preview);
        await tx`INSERT INTO studio_publications(id,draft_id,revision,request_hash,preview_hash,payload_json,owner_sub,status,created_at,expires_at,result_json,updated_at) VALUES(${input.operation_id},${input.draft_id},${input.expected_revision},${requestHash},${input.preview_hash},${raw},${p.sub},'requested',${now},${input.confirm_until},'{}',${now})`;
        return {publication:{id:input.operation_id,status:'requested',delivery_mode:input.delivery_mode,delivery_label:deliveryLabel(input.delivery_mode),review_mode:'owner_manual',model_scores:null,published:false,api_calls:0},
          next_action:input.delivery_mode==='publish_now'
            ?'已记录立即发布请求，等待中央发布器核验及发送；这不是发布成功回执。'
            :'已记录随机排队请求，等待服务器核验与原排期；这不是发布成功回执。'};
      });
    },
    async status({operation_id},p){permission(p);uuid(operation_id);return transaction(false,async tx=>{
      const row=(await tx`SELECT * FROM studio_publications WHERE id=${operation_id}`)[0];
      if(!row||row.owner_sub!==p.sub)throw new StudioError('operation_not_found',404);
      return {publication:rowDTO(row)};
    });},
  };
}
function rowDTO(row) {
  const {result,published:verified}=publicationReceipt(row);
  const delivery_mode=storedDeliveryMode(row);
  return {id:uuid(row.id),draft_id:uuid(row.draft_id),revision:row.revision,status:row.status,
    delivery_mode,delivery_label:deliveryLabel(delivery_mode),
    review_mode:'owner_manual',model_scores:null,published:verified,
    result,created_at:row.created_at,updated_at:row.updated_at};
}
