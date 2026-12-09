/* Read-only projection of persisted V2 samples. Never authorizes a draft or a
   publication. Event scores are deliberately omitted; public counters and
   growth are revalidated/recomputed, and the deployed scope must match. */
const KEYS = ['likes','reposts','replies','quotes','views'];
const time = v => typeof v === 'string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|\+00:00)$/.test(v) && Number.isFinite(Date.parse(v)) && new Date(v).toISOString().slice(0,19) === v.slice(0,19);
const id = v => typeof v === 'string' && /^[1-9][0-9]{0,24}$/.test(v);
const metrics = v => v && Object.keys(v).length === 5 && KEYS.every(k => Object.hasOwn(v,k) && (v[k] === null || Number.isSafeInteger(v[k]) && v[k] >= 0 && v[k] <= 1e15));
const close = (a,b) => typeof a === 'number' && Number.isFinite(a) && Math.abs(a-b) < 0.000002;
const safeText = v => typeof v === 'string' && !/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(v)
  && !/(?:sk-[a-zA-Z0-9_-]{12,}|cfat_[a-zA-Z0-9_-]{12,}|postgres(?:ql)?:\/\/|bearer\s+[\w.-]{12,}|(?:auth_token|ct0|api_key)\s*[=:])/i.test(v);
export function displayConfig(value) {
  if (!value || value.enabled !== true) return {enabled:false};
  const allowed = ['enabled','backend','scope','scope_hash','config_fingerprint','max_snapshot_age_hours','lookback_hours','minimum_sample_minutes','max_requests'];
  if (Object.keys(value).some(k => !allowed.includes(k)) || !['official_api','agent_reach'].includes(value.backend)
      || !safeText(value.scope) || !value.scope.length || value.scope.length > 200
      || !['scope_hash','config_fingerprint'].every(k => /^[a-f0-9]{64}$/.test(value[k] || ''))
      || !Number.isFinite(value.max_snapshot_age_hours) || value.max_snapshot_age_hours < .25 || value.max_snapshot_age_hours > 24
      || !Number.isFinite(value.lookback_hours) || value.lookback_hours < 1 || value.lookback_hours > 168
      || !Number.isFinite(value.minimum_sample_minutes) || value.minimum_sample_minutes < 10 || value.minimum_sample_minutes > 1440
      || !Number.isInteger(value.max_requests) || value.max_requests < 1 || value.max_requests > 6) throw Error('TRACKING_DISPLAY_INVALID');
  return {...value};
}
export function sanitizeAgentTrends(report, now, expected) {
  const empty = status => ({status,scope:expected?.scope || '', observed_at:null,records:[],
    scope_notice:'仅代表有限的中文公开讨论样本，不是 X 全站热榜。',
    evidence_notice:'浏览次数不是独立人数；互动不证明事实，也不代表审核通过。'});
  let cfg; try {cfg=displayConfig(expected);} catch {return empty('invalid_snapshot');}
  if (!cfg.enabled) return empty('disabled');
  if (!report) return empty('not_sampled');
  if (report.version !== 2 || report.backend !== 'agent_reach' || cfg.backend !== 'agent_reach'
      || report.source !== 'Agent Reach / restricted X public-post reader' || report.reader !== 'twitter_cli'
      || report.scope !== cfg.scope || report.scope_hash !== cfg.scope_hash || report.config_fingerprint !== cfg.config_fingerprint
      || report.manual_preview !== false || report.ai_calls !== 0 || report.publication_calls !== 0
      || report.sample_is_exhaustive !== false || !time(report.checked_at) || Date.parse(report.checked_at)>now) return empty('invalid_snapshot');
  const known = ['sampled','failed','disabled','missing_credentials','connection_unavailable','cooldown_active','concurrent_run_skipped','duplicate_sample_skipped','not_sampled','invalid_snapshot','expired','discovery_only'];
  if (!known.includes(report.status)) return empty('invalid_snapshot');
  if (report.status !== 'sampled') return {...empty(report.status),checked_at:report.checked_at};
  const c=report.connection;
  if (report.reason !== '' || !time(report.observed_at) || Date.parse(report.observed_at)>Date.parse(report.checked_at) || !c || c.status !== 'ok' || c.online_verified !== true
      || c.credential_present !== true || c.available !== true || c.browser_credentials_accessed !== false || c.checked_at !== report.checked_at
      || report.max_requests !== cfg.max_requests || !Number.isInteger(report.requests_attempted)
      || report.requests_attempted < 1 || report.requests_attempted > cfg.max_requests || report.requests_completed !== report.requests_attempted
      || !Array.isArray(report.records) || report.records.length>120 || report.sample_count !== report.records.length) return empty('invalid_snapshot');
  if (now-Date.parse(report.observed_at)>=cfg.max_snapshot_age_hours*3600000) return {...empty('expired'),observed_at:report.observed_at};
  const records=[], seen=new Set();
  for(const r of report.records){
    if(!r || !id(r.id) || seen.has(r.id) || !(r.author_id===null || id(r.author_id))
      || !(r.author_handle===null || typeof r.author_handle==='string' && /^[A-Za-z0-9_]{1,15}$/.test(r.author_handle))
      || (!r.author_id && !r.author_handle) || !safeText(r.text) || r.text.length<1 || r.text.length>25000
      || !['reader_author_id','reader_public_handle'].includes(r.identity_source) || typeof r.context_complete!=='boolean'
      || !metrics(r.metrics) || !time(r.created_at) || !time(r.observed_at) || Date.parse(r.created_at)>Date.parse(r.observed_at)
      || now-Date.parse(r.observed_at)>=cfg.max_snapshot_age_hours*3600000 || Date.parse(r.observed_at)>Date.parse(report.observed_at) || Date.parse(report.observed_at)-Date.parse(r.created_at)>cfg.lookback_hours*3600000
      || !Array.isArray(r.observations) || r.observations.length<1 || r.observations.length>2) return empty('invalid_snapshot');
    try {const u=new URL(r.url);if(u.protocol!=='https:' || !['x.com','www.x.com'].includes(u.hostname) || u.username || u.password || u.port || u.search || u.hash
      || !new RegExp('^/(?:[A-Za-z0-9_]{1,15}|i/web)/status/'+r.id+'/?$').test(u.pathname))throw Error();}catch{return empty('invalid_snapshot');}
    seen.add(r.id);
    if(r.observations.some(o=>!o || !time(o.observed_at) || !metrics(o.metrics) || Date.parse(o.observed_at)<Date.parse(r.created_at) || Date.parse(o.observed_at)>Date.parse(r.observed_at)))return empty('invalid_snapshot');
    const last=r.observations.at(-1);
    if(last.observed_at!==r.observed_at || KEYS.some(k=>last.metrics[k]!==r.metrics[k]))return empty('invalid_snapshot');
    let velocity=null,growth=null;
    if(r.observations.length===2){
      const first=r.observations[0], elapsed=(Date.parse(last.observed_at)-Date.parse(first.observed_at))/1000;
      if(!Array.isArray(report.baseline?.records) || report.baseline.records.length>120 || report.baseline.records.some(p=>!p || !id(p.id)))return empty('invalid_snapshot');
      const prior=report.baseline.records.find(p=>p.id===r.id);
      const baseline=Array.isArray(prior?.observations)?prior.observations.at(-1):null;
      if(!prior || prior.author_id!==r.author_id || prior.created_at!==r.created_at
        || (r.author_id===null && prior.author_handle?.toLowerCase()!==r.author_handle?.toLowerCase())
        || !baseline || baseline.observed_at!==first.observed_at || KEYS.some(k=>baseline.metrics?.[k]!==first.metrics[k]))return empty('invalid_snapshot');
      if(elapsed<cfg.minimum_sample_minutes*60 || elapsed>86400)return empty('invalid_snapshot');
      if(KEYS.slice(0,4).every(k=>first.metrics[k]!==null && last.metrics[k]!==null && last.metrics[k]>=first.metrics[k])){
        const deltas=Object.fromEntries(KEYS.map(k=>[k,first.metrics[k]!==null && last.metrics[k]!==null && last.metrics[k]>=first.metrics[k]?last.metrics[k]-first.metrics[k]:null]));
        const delta=KEYS.slice(0,4).reduce((n,k)=>n+deltas[k],0);velocity=Math.round(delta*3600/elapsed*1e6)/1e6;
        growth={from_observed_at:first.observed_at,to_observed_at:last.observed_at,interval_minutes:Math.round(elapsed/60*1e6)/1e6,deltas,interactions_delta:delta,interactions_per_hour:velocity};
      }
    }
    if(growth ? !r.growth || r.growth.from_observed_at!==growth.from_observed_at || r.growth.to_observed_at!==growth.to_observed_at
      || !close(r.growth.interval_minutes,growth.interval_minutes) || !close(r.growth.interactions_per_hour,velocity)
      || r.growth.interactions_delta!==growth.interactions_delta || KEYS.some(k=>r.growth.deltas?.[k]!==growth.deltas[k]) : r.growth!==null)return empty('invalid_snapshot');
    if(velocity===null ? r.velocity_per_hour!==null : !close(r.velocity_per_hour,velocity))return empty('invalid_snapshot');
    const total=KEYS.slice(0,4).some(k=>r.metrics[k]===null)?null:KEYS.slice(0,4).reduce((n,k)=>n+r.metrics[k],0);
    if(total!==r.total_interactions)return empty('invalid_snapshot');
    records.push({id:r.id,url:'https://x.com/i/web/status/'+r.id,text:r.text,author_id:r.author_id,author_handle:r.author_handle,
      created_at:r.created_at,observed_at:r.observed_at,metrics:{...r.metrics},total_interactions:total,
      velocity_per_hour:velocity,growth,context_complete:r.context_complete});
  }
  return {...empty('sampled'), observed_at:report.observed_at,records, requests_completed:report.requests_completed};
}
