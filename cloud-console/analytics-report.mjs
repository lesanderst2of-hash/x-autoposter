/* Fixed analytics contract, mirrored by xautoposter.analytics and golden tests. */
export const POST_METRICS=['impressions','likes','replies','reposts','quotes','bookmarks','profile_clicks','attributed_follows'];
export const DAY_METRICS=['impressions','interactions','net_follows','profile_visits','followers_total'];
export const CATEGORY_VERSION=2;
export const PURPOSES=['ai_news','hot_take','tool_review','life_discussion','project_intro'];
export const BASELINE_MIX={ai_news:30,hot_take:20,tool_review:15,life_discussion:15,project_intro:20};
export const TYPES=[...PURPOSES,'quote','tool_share','question','other'];
export const GROWTH_METRICS=['replies','profile_clicks','attributed_follows'];
export const PROVIDERS=['buffer','x_official','csv'];
export class AnalyticsError extends Error {constructor(code,status=400){super(code);this.code=code;this.status=status;}}
const fail=code=>{throw new AnalyticsError(code);};
export const xID=value=>typeof value==='string'&&/^[1-9][0-9]{0,24}$/.test(value);
export function timestamp(value){
  if(typeof value!=='string'||!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)$/.test(value))fail('invalid_timestamp');
  const n=Date.parse(value);if(!Number.isFinite(n))fail('invalid_timestamp');
  // Date.parse rolls impossible dates; validate the literal calendar as well.
  const literal=value.slice(0,10),d=new Date(literal+'T00:00:00Z');
  if(d.toISOString().slice(0,10)!==literal||Number(value.slice(11,13))>23||Number(value.slice(14,16))>59||Number(value.slice(17,19))>59)fail('invalid_timestamp');
  return n;
}
export function canonicalTime(value){
  const n=timestamp(value),iso=new Date(n).toISOString();
  const fraction=/\.(\d{1,6})/.exec(value)?.[1]||'';
  // Preserve the sub-millisecond digits Python stores, after UTC conversion.
  return iso.slice(0,23)+fraction.padEnd(6,'0').slice(3)+'+00:00';
}
export function metrics(value,names=POST_METRICS){
  if(!value||typeof value!=='object'||Array.isArray(value)||Object.keys(value).some(k=>!names.includes(k)))fail('unsupported_metric');
  return Object.fromEntries(names.map(k=>{
    const n=value[k]??null;if(n!==null&&(!Number.isSafeInteger(n)||n<(k==='net_follows'?-1000000000:0)))fail('invalid_metric');
    return [k,n];
  }));
}
export const packed=value=>JSON.stringify(Array.isArray(value)?value.map(v=>JSON.parse(packed(v))):value&&typeof value==='object'?Object.fromEntries(Object.keys(value).sort().map(k=>[k,JSON.parse(packed(value[k]))])):value);
export async function hash(value){return [...new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(value)))].map(n=>n.toString(16).padStart(2,'0')).join('');}
function json(raw,limit=1000000){if(typeof raw!=='string'||raw.length>limit)fail('invalid_stored_data');return JSON.parse(raw);}
function sourceValue(raw){try{return typeof raw==='string'?json(raw):raw;}catch{return null;}}
function categoryFields(post,source){
  const legacy=![...PURPOSES,'other'].includes(post.content_type)||String(post.label_basis||'').startsWith('format_heuristic');
  const result={content_type:legacy?'other':post.content_type,legacy_content_type:legacy?post.content_type:null,legacy_category_unknown:legacy};
  const previous=source?.category_legacy;
  if(!post.analytics_label_applied&&post.content_type==='other'&&previous?.unknown===true&&typeof previous.content_type==='string'&&[...previous.content_type].length>0&&[...previous.content_type].length<=64)return {...result,legacy_content_type:previous.content_type,legacy_category_unknown:true};
  return result;
}
function sourceFields(value){
  const source_urls=(Array.isArray(value)?value:Array.isArray(value?.urls)?value.urls:[]).filter(url=>typeof url==='string');
  const result={source_urls,native_quote:null,publication_form:'unknown',quote_id:null};
  if(!value||Array.isArray(value)||typeof value!=='object')return result;
  const publication=value.publication;
  if(publication?.format==='native_quote'&&xID(publication.quote_id))return {...result,native_quote:true,publication_form:'native_quote',quote_id:publication.quote_id};
  if(publication?.format==='standalone'&&publication.quote_id==null)return {...result,native_quote:false,publication_form:'standalone'};
  return result;
}
export function features(text){
  const body=text.replace(/https:\/\/\S+/g,'').trim(),characters=[...body].length;
  return {characters,opening:[...body.split(/[。！？!?\n]/)[0]].slice(0,160).join(''),question_count:(body.match(/[?？]/g)||[]).length,length_band:characters<=150?'short':characters<=300?'medium':'long'};
}
export function dashboard(posts,snapshots,accountDays,now,{provider='buffer',hours=24,days=28}={}){
  if(!PROVIDERS.includes(provider)||![24,72,168].includes(hours)||!Number.isInteger(days)||days<7||days>90)fail('invalid_window');
  const day=86400000,cutoff=now-days*day,rows=[];
  const eligible=posts.filter(p=>timestamp(p.published_at)>=cutoff&&timestamp(p.published_at)+hours*3600000<=now);
  const byPost=new Map();
  for(const s of snapshots){
    if(s.provider!==provider||timestamp(s.observed_at)>now||timestamp(s.source_updated_at)>now)continue;
    const list=byPost.get(s.post_id)||[];list.push(s);byPost.set(s.post_id,list);
  }
  for(const p of eligible){
    const due=timestamp(p.published_at)+hours*3600000;
    const s=(byPost.get(p.id)||[]).filter(s=>timestamp(s.source_updated_at)>=due&&timestamp(s.source_updated_at)<=due+day).sort((a,b)=>a.source_updated_at.localeCompare(b.source_updated_at)||a.id.localeCompare(b.id))[0];
    if(!s)continue;
    const m=metrics(json(s.metrics_json)),source=sourceValue(p.sources_json),per1000={};
    for(const key of POST_METRICS.filter(k=>k!=='impressions'))per1000[key]=m[key]!==null&&m.impressions>0?Math.round(m[key]*1000/m.impressions*10000)/10000:null;
    const sum=['likes','replies','reposts','quotes'].every(k=>m[k]!==null)?m.likes+m.replies+m.reposts+m.quotes:null;
    rows.push({post_id:p.id,x_id:p.x_id,published_at:p.published_at,text:p.text,...categoryFields(p,source),topic:p.topic,copy_version:p.copy_version,label_basis:p.label_basis,strategy_id:p.strategy_id,...sourceFields(source),
      snapshot_id:s.id,provider,source_updated_at:s.source_updated_at,observed_at:s.observed_at,
      actual_age_hours:Math.round((timestamp(s.source_updated_at)-timestamp(p.published_at))/3600)/1000,
      metrics:m,per_1000:per1000,interactions:sum,interactions_per_1000:sum!==null&&m.impressions>0?Math.round(sum*1000/m.impressions*10000)/10000:null,
      features:features(p.text),length_band:features(p.text).length_band,question_form:features(p.text).question_count?'question':'no_question',hour_china:new Date(timestamp(p.published_at)+8*3600000).getUTCHours()});
  }
  const growthComparable=r=>GROWTH_METRICS.every(key=>r.per_1000[key]!==null);
  const labelFor=(r,key)=>r[key]===null?'baseline':String(r[key]);
  const groups=key=>[...new Set(rows.map(r=>labelFor(r,key)))].sort().map(label=>{
    const set=rows.filter(r=>labelFor(r,key)===label),known=set.filter(r=>r.per_1000.likes!==null),rates={},counts={},totals={},denominators={},metricCoverage={};
    for(const k of POST_METRICS.slice(1)){
      const measured=set.filter(r=>r.metrics.impressions>0&&r.metrics[k]!==null),denom=measured.reduce((a,r)=>a+r.metrics.impressions,0);
      rates[k]=denom?Math.round(measured.reduce((a,r)=>a+r.metrics[k],0)*1000/denom*10000)/10000:null;counts[k]=measured.length;
      totals[k]=measured.length?measured.reduce((a,r)=>a+r.metrics[k],0):null;denominators[k]=measured.length?denom:null;
      metricCoverage[k]={known_posts:measured.length,eligible_posts:set.length,fraction:Math.round(measured.length/set.length*10000)/10000};
    }
    const impressions=set.filter(r=>r.metrics.impressions!==null),growthCount=set.filter(growthComparable).length;
    return {label,sample_count:set.length,comparable_count:known.length,per_1000:rates,metric_sample_counts:counts,
      growth_comparable_count:growthCount,total_impressions:impressions.length?impressions.reduce((sum,r)=>sum+r.metrics.impressions,0):null,impression_sample_count:impressions.length,
      metric_totals:totals,metric_impressions:denominators,metric_coverage:metricCoverage,growth_conclusion:growthCount>=20?'descriptive_only':'insufficient',
      confidence:known.length>=10?'descriptive_only':'insufficient',post_ids:set.map(r=>r.post_id)};
  });
  const comparable=rows.filter(r=>r.per_1000.likes!==null).length,growthCount=rows.filter(growthComparable).length;
  const latestFirst=(a,b)=>timestamp(b.published_at)-timestamp(a.published_at)||a.post_id.localeCompare(b.post_id);
  const ranked=[...rows].sort((a,b)=>(b.per_1000.replies!==null)-(a.per_1000.replies!==null)||(b.per_1000.replies??0)-(a.per_1000.replies??0)||latestFirst(a,b));
  return {version:1,category_version:CATEGORY_VERSION,provider,checkpoint_hours:hours,snapshot_tolerance_hours:24,period_days:days,
    eligible_published_posts:eligible.length,measured_posts:rows.length,comparable_posts:comparable,
    growth_comparable_posts:growthCount,conversion_metrics:GROWTH_METRICS,growth_conclusion:growthCount<20?'insufficient':'descriptive_only',
    conclusion:comparable<10?'insufficient':'descriptive_only',coverage:Object.fromEntries(POST_METRICS.map(k=>[k,rows.filter(r=>r.metrics[k]!==null).length])),
    rankings:ranked,ranking_metric:'replies',
    content_types:groups('content_type'),publication_forms:groups('publication_form'),posting_hours_china:groups('hour_china'),copy_versions:groups('copy_version'),strategies:groups('strategy_id'),
    topics:groups('topic'),length_bands:groups('length_band'),question_forms:groups('question_form'),opening_examples:[...rows].sort(latestFirst).slice(0,10).map(r=>({post_id:r.post_id,opening:r.features.opening,likes_per_1000:r.per_1000.likes,replies_per_1000:r.per_1000.replies,profile_clicks_per_1000:r.per_1000.profile_clicks,attributed_follows_per_1000:r.per_1000.attributed_follows})),
    opening_examples_basis:'latest_published_examples_not_success_templates',
    account_daily:accountDays.filter(r=>r.provider==='csv'&&r.day>=new Date(cutoff).toISOString().slice(0,10)&&timestamp(r.observed_at)<=now).map(r=>({day:r.day,provider:r.provider,observed_at:r.observed_at,metrics:metrics(json(r.metrics_json),DAY_METRICS)}))};
}
function csvRows(raw){
  if(typeof raw!=='string'||new TextEncoder().encode(raw).length>1000000)fail('csv_size_limit');
  raw=raw.replace(/^\uFEFF/,'');const rows=[];let row=[],cell='',quoted=false,closed=false;
  for(let i=0;i<=raw.length;i++){
    const c=raw[i];
    if(quoted){if(c===undefined)fail('csv_unclosed_quote');if(c==='"'){if(raw[i+1]==='"'){cell+='"';i++;}else{quoted=false;closed=true;}}else cell+=c;continue;}
    if(c==='"'){if(cell||closed)fail('csv_quote');quoted=true;continue;}
    if(c===','||c==='\n'||c==='\r'||c===undefined){
      row.push(cell);cell='';closed=false;
      if(c!==','){if(c==='\r'&&raw[i+1]==='\n')i++;if(row.length>1||row[0]!=='')rows.push(row);row=[];}
    }else{if(closed)fail('csv_after_quote');cell+=c;}
    if(rows.length>501)fail('csv_row_limit');
  }
  return rows;
}
export function parseCSV(raw,kind,now){
  const names=kind==='posts'?POST_METRICS:kind==='account'?DAY_METRICS:null;if(!names)fail('csv_kind');
  const required=kind==='posts'?['post_id','account_id','x_id','source_updated_at','observed_at']:['account_id','day','observed_at'];
  const [headers,...rows]=csvRows(raw);
  if(!headers||new Set(headers).size!==headers.length||!required.every(k=>headers.includes(k))||headers.some(k=>![...required,...names].includes(k))||!rows.length||rows.length>500)fail('csv_columns_or_rows');
  return rows.map(values=>{
    if(values.length!==headers.length)fail('csv_row_shape');const row=Object.fromEntries(headers.map((k,i)=>[k,values[i].trim()]));
    if(!xID(row.account_id)||timestamp(row.observed_at)>now)fail('csv_account_or_time');
    const m={};for(const k of names){const s=row[k]||'';if(['','unknown','未知'].includes(s))m[k]=null;else if(/^-?[0-9]{1,16}$/.test(s))m[k]=Number(s);else fail('csv_metric_not_integer');}
    row.metrics=metrics(m,names);
    if(kind==='posts'){if(!xID(row.x_id)||!row.post_id||row.post_id.length>128||timestamp(row.source_updated_at)>timestamp(row.observed_at))fail('csv_identity_or_time');row.source_updated_at=canonicalTime(row.source_updated_at);}
    else{if(!/^\d{4}-\d\d-\d\d$/.test(row.day)||new Date(row.day+'T00:00:00Z').toISOString().slice(0,10)!==row.day||row.day>=new Date(timestamp(row.observed_at)).toISOString().slice(0,10))fail('completed_utc_day_required');}
    row.observed_at=canonicalTime(row.observed_at);return Object.fromEntries([...required.map(k=>[k,row[k]]),['metrics',row.metrics]]);
  });
}
