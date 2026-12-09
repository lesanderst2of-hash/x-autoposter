import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {dashboard,parseCSV,metrics,canonicalTime,AnalyticsError,TYPES,PURPOSES,BASELINE_MIX,CATEGORY_VERSION,GROWTH_METRICS} from '../analytics-report.mjs';
import {createAnalyticsConsole,importRows} from '../analytics-console.mjs';
const NOW=Date.parse('2026-10-18T00:00:00Z'),account='1234567890123456789',csrf='a'.repeat(64);
const env={TEAM_DOMAIN:'https://fixture.cloudflareaccess.com',CONSOLE_ORIGIN:'https://x-autoposter-console.fixture.workers.dev',OWNER_EMAIL:'owner@example.com',POLICY_AUD:'a'.repeat(32),HYPERDRIVE_CACHE_DISABLED:'true',HYPERDRIVE:{connectionString:'postgresql://fixture.invalid/app'},ANALYTICS_ACCOUNT_ID:account};
const session={identity:{email:'owner@example.com'},csrf_token:csrf};
function worker({auth=async()=>session,query=async()=>[],...options}={}){
  const calls=[];let connects=0,baseCalls=0;
  const tx=async(strings,...values)=>{const sql=strings.join('?');calls.push({sql,values});return query(sql,values);};
  const connect=async()=>{connects++;return {begin:async(mode,fn)=>{calls.push({mode});return fn(tx);},end:async()=>{}};};
  const app=createAnalyticsConsole({base:{fetch:async()=>{baseCalls++;return new Response('existing routes');}},authenticate:auth,connect,clock:()=>NOW,...options});
  return {app,calls,get connects(){return connects;},get baseCalls(){return baseCalls;}};
}
const req=(path='/api/analytics',method='GET',body,headers={})=>new Request(env.CONSOLE_ORIGIN+path,{method,...(body?{body:JSON.stringify(body)}:{}),headers:{...(method==='POST'?{'Content-Type':'application/json','Origin':env.CONSOLE_ORIGIN,'X-CSRF-Token':csrf}:{}),...headers}});

test('new routes delegate original posting and health without a database connection',async()=>{
  const w=worker();for(const p of ['/api/overview','/api/control','/api/posts','/app.js','/health'])assert.equal(await (await w.app.fetch(req(p),env)).text(),'existing routes');assert.equal(w.connects,0);assert.equal(w.baseCalls,5);
});
test('missing account binding stays disabled without reading any database',async()=>{
  const w=worker(),response=await w.app.fetch(req(),{...env,ANALYTICS_ACCOUNT_ID:''});assert.equal((await response.json()).state,'not_configured');assert.equal(w.connects,0);
});
test('owner authentication is mandatory for static pages and all endpoints',async()=>{
  for(const path of ['/analytics','/analytics.js','/analytics.css','/api/analytics','/api/analytics/import','/api/analytics/strategy']){
    const w=worker({auth:async()=>({identity:{email:'attacker@example.com'},csrf_token:csrf})});assert.equal((await w.app.fetch(req(path),env)).status,403);assert.equal(w.connects,0);
  }
});
test('missing private schema is explicit, never auto-installed',async()=>{
  const w=worker({query:async sql=>sql.includes('to_regclass')?[{installed:null}]:[]});const r=await w.app.fetch(req(),env);assert.equal((await r.json()).state,'not_installed');assert.ok(!w.calls.some(c=>/CREATE|INSERT|UPDATE|DELETE/i.test(c.sql||'')));assert.ok(w.calls.some(c=>c.mode==='read only'));
});
test('database failures never disclose connection strings or raw exception messages',async()=>{
  const w=worker({query:async()=>{throw Error('postgresql://secret@private.example / sensitive SQL');}});const r=await w.app.fetch(req(),env),text=await r.text();assert.equal(r.status,503);assert.ok(!text.includes('secret'));assert.ok(!text.includes('SQL'));assert.equal(w.connects,1);
});
test('NOINHERIT console sessions activate only the transaction-local analytics role',async()=>{
  const read=worker({query:async sql=>sql.includes('to_regclass')?[{installed:null}]:[]});
  assert.equal((await read.app.fetch(req(),env)).status,200);
  assert.equal(read.calls[1].sql,'SET LOCAL ROLE xanalytics_read');
  assert.ok(read.calls.findIndex(c=>c.sql?.includes('search_path'))>1);
  const id='1'.repeat(64),write=worker({query:async sql=>sql.includes('advisory')?[{acquired:true}]:sql.includes('SELECT * FROM analytics_strategies')?[{id,status:'proposed'}]:[]});
  assert.equal((await write.app.fetch(req('/api/analytics/strategy','POST',{id,action:'approve'}),env)).status,200);
  assert.equal(write.calls[1].sql,'SET LOCAL ROLE xanalytics_write');
  assert.ok(![...read.calls,...write.calls].some(c=>/GRANT|ALTER ROLE|SET SESSION|BYPASSRLS/.test(c.sql||'')));
});
test('refused analytics role activation stops before any read or mutation without retry',async()=>{
  const w=worker({query:async sql=>{if(sql.startsWith('SET LOCAL ROLE'))throw Error('role details must remain private');return [];}});
  const response=await w.app.fetch(req(),env),body=await response.json();
  assert.equal(response.status,503);assert.equal(body.error,'analytics_unavailable');
  assert.equal(w.connects,1);assert.equal(w.calls.filter(c=>c.sql).length,1);
  assert.ok(!JSON.stringify(body).includes('role details'));
});
test('CSRF and origin guards refuse CSV and strategy writes before database work',async()=>{
  for(const path of ['/api/analytics/import','/api/analytics/strategy'])for(const headers of [{'X-CSRF-Token':'wrong'},{Origin:'https://evil.example'},{'Sec-Fetch-Site':'cross-site'},{'Content-Type':'text/plain'}]){
    const w=worker();const r=await w.app.fetch(req(path,'POST',{},headers),env);assert.equal(r.status,403);assert.equal(w.connects,0);
  }
});
test('static assets preserve CSP, no-store and owner boundary',async()=>{
  const w=worker(),r=await w.app.fetch(req('/analytics'),{...env,ASSETS:{fetch:async()=>new Response('page')}});assert.equal(r.status,200);assert.match(r.headers.get('Content-Security-Policy'),/default-src 'none'/);assert.match(r.headers.get('Cache-Control'),/no-store/);assert.equal(r.headers.get('Access-Control-Allow-Origin'),null);
});
test('fixed canonical timestamps retain Python microseconds',()=>{
  assert.equal(canonicalTime('2026-10-17T18:30:00.123456+08:00'),'2026-10-17T10:30:00.123456+00:00');
  for(const raw of ['2026-02-30T00:00:00Z','2026-10-17T00:00:00','2026-10-17T26:00:00Z'])assert.throws(()=>canonicalTime(raw));
});
const csv='post_id,account_id,x_id,source_updated_at,observed_at,impressions,likes\np1,'+account+',2111000000000000001,2026-10-17T19:00:00Z,2026-10-18T00:00:00Z,1000,10\n';
test('CSV unknown values stay null, zeros stay zero, formulas and account-day partials fail',()=>{
  const row=parseCSV(csv,'posts',NOW)[0];assert.equal(row.metrics.likes,10);assert.equal(row.metrics.quotes,null);
  assert.equal(parseCSV(csv.replace(',1000,10',',0,0'),'posts',NOW)[0].metrics.likes,0);
  for(const bad of [csv.replace(',1000,10',',=1+2,10'),csv.replace(',likes\n',',impressions\n'),csv.replace(',1000,10',',NaN,10')])assert.throws(()=>parseCSV(bad,'posts',NOW),AnalyticsError);
  assert.throws(()=>parseCSV('account_id,day,observed_at\n'+account+',2026-10-18,2026-10-18T00:00:00Z','account',NOW));
});
test('preview never writes; immutable duplicate and mixed-account files are refused',async()=>{
  const calls=[];const tx=async(s,...v)=>{const sql=s.join('?');calls.push(sql);if(sql.startsWith('SELECT account_id'))return [{account_id:account,x_id:'2111000000000000001',published_at:'2026-10-16T18:00:00.000000+00:00'}];return [];};
  const rows=parseCSV(csv,'posts',NOW);assert.equal((await importRows(tx,rows,'posts',account,false)).mode,'preview');assert.ok(!calls.some(c=>c.startsWith('INSERT')||c.startsWith('UPDATE')));
  await assert.rejects(importRows(tx,rows,'posts','999',true),AnalyticsError);
  await assert.rejects(importRows(tx,[...rows,{...rows[0],metrics:{...rows[0].metrics,likes:11}}],'posts',account,true),AnalyticsError);
});
test('successful CSV apply updates analysis only, never posting or costs',async()=>{
  const calls=[];const tx=async(s,...v)=>{const sql=s.join('?');calls.push(sql);if(sql.startsWith('SELECT account_id'))return [{account_id:account,x_id:'2111000000000000001',published_at:'2026-10-16T18:00:00.000000+00:00'}];return [];};
  await importRows(tx,parseCSV(csv,'posts',NOW),'posts',account,true);
  assert.equal(calls.filter(c=>c.startsWith('INSERT')).length,1);assert.ok(!calls.some(c=>/xautoposter|api_usage|control|createPost/.test(c)));
});
test('strategy approval records only seven-day isolated eligibility and history',async()=>{
  const id='1'.repeat(64),w=worker({query:async sql=>sql.includes('advisory')?[{acquired:true}]:sql.includes('SELECT * FROM analytics_strategies')?[{id,status:'proposed'}]:[]});
  const response=await w.app.fetch(req('/api/analytics/strategy','POST',{id,action:'approve'}),env);assert.equal(response.status,200);assert.equal((await response.json()).production_changed,false);
  const writes=w.calls.filter(c=>/^(?:INSERT|UPDATE)/.test(c.sql||''));assert.equal(writes.length,2);assert.ok(writes.every(c=>/analytics_strategies|analytics_strategy_events/.test(c.sql)));assert.ok(!w.calls.some(c=>/xautoposter|prompt|daily_target|xdiscovery/.test(c.sql||'')));
});
test('body size and mutation-shaped payloads are refused without repeat',async()=>{
  const w=worker();for(const p of [{action:'publish',id:'1'.repeat(64)},{id:'1'.repeat(64),action:'approve',min_score:0}])assert.equal((await w.app.fetch(req('/api/analytics/strategy','POST',p),env)).status,400);
  assert.equal(w.connects,0);
});
test('golden dataset matches Python cohort, null and metric computations',async()=>{
  const f=JSON.parse(await readFile(new URL('./analytics.fixture.json',import.meta.url),'utf8'));
  for(const mode of ['buffer','csv','x_official'])for(const hours of [24,72,168]){
    const actual=dashboard(f.posts,f.snapshots,f.account_days,NOW,{provider:mode,hours,days:28}),expected=f.expected[mode+'-'+hours];
    for(const k of ['version','category_version','eligible_published_posts','measured_posts','comparable_posts','growth_comparable_posts','conversion_metrics','growth_conclusion','conclusion','coverage','rankings','ranking_metric','content_types','publication_forms','posting_hours_china','copy_versions','strategies','topics','length_bands','question_forms','opening_examples','opening_examples_basis','account_daily'])assert.deepEqual(actual[k],expected[k],mode+' '+hours+' '+k);
  }
});

test('ready dashboard reads latest labels and saved weekly evidence without provider requests',async()=>{
  const fixture=JSON.parse(await readFile(new URL('./analytics.fixture.json',import.meta.url),'utf8'));
  const first=fixture.posts[0],w=worker({query:async sql=>{
    if(sql.includes('to_regclass'))return [{installed:'xanalytics.analytics_meta'}];
    if(sql.includes('SELECT version'))return [{version:1}];
    if(sql.includes('SELECT DISTINCT ON'))return [{post_id:first.id,content_type:'hot_take',topic:'owner classification',label_basis:'owner-v2'}];
    if(sql.startsWith('SELECT * FROM analytics_posts'))return fixture.posts;
    if(sql.includes('SELECT s.*'))return fixture.snapshots;
    if(sql.includes('SELECT * FROM analytics_account_days'))return fixture.account_days;
    if(sql.includes('FROM analytics_reports'))return [{id:'report',week_start:'2026-10-12',report_json:'{}',ai_status:'not_requested'}];
    return [];
  }});
  const response=await w.app.fetch(req(),env),body=await response.json();
  assert.equal(response.status,200);assert.equal(body.state,'ready');assert.equal(body.api_calls,0);
  assert.equal(body.report.rankings.find(p=>p.post_id===first.id).label_basis,'owner-v2');
  assert.equal(body.reports[0].report_json,'{}');
  assert.match(body.capabilities.follows,/明确归因到单帖/);
  assert.match(body.capabilities.follows,/不分摊给帖子/);
  assert.match(body.capabilities.adaptive_strategy,/已保存/);
  assert.ok(w.calls.some(c=>c.mode==='read only'));
  assert.ok(!w.calls.some(c=>/INSERT|UPDATE|DELETE/.test(c.sql||'')));
});

test('conversion groups use per-metric exposure denominators and retain unknown attribution',async()=>{
  const f=JSON.parse(await readFile(new URL('./analytics.fixture.json',import.meta.url),'utf8'));
  const posts=Array.from({length:4},(_,index)=>({...f.posts[0],id:'p'+index,x_id:String(9000+index),content_type:index===3?'life_discussion':'tool_review',published_at:'2026-10-13T00:00:00.000000+00:00'}));
  const input=[
    {impressions:100,likes:0,replies:10,profile_clicks:2,attributed_follows:1},
    {impressions:9900,likes:9000,replies:0,profile_clicks:0,attributed_follows:0},
    {impressions:50000,likes:30000,replies:5,profile_clicks:null,attributed_follows:null},
    {impressions:0,likes:1,replies:5,profile_clicks:1,attributed_follows:1},
  ];
  const snapshots=posts.map((p,index)=>({id:'s'+index,post_id:p.id,provider:'csv',source_updated_at:'2026-10-16T00:00:00.000000+00:00',observed_at:'2026-10-17T00:00:00.000000+00:00',metrics_json:JSON.stringify(input[index])}));
  const result=dashboard(posts,snapshots,[{provider:'csv',day:'2026-10-16',observed_at:'2026-10-17T00:00:00Z',metrics_json:JSON.stringify({net_follows:1000000,profile_visits:500000})}],NOW,{provider:'csv',hours:72});
  const group=result.content_types.find(g=>g.label==='tool_review');
  assert.equal(group.sample_count,3);assert.equal(group.growth_comparable_count,2);
  assert.equal(group.per_1000.replies,.25);assert.equal(group.per_1000.profile_clicks,.2);assert.equal(group.per_1000.attributed_follows,.1);
  assert.equal(group.total_impressions,60000);assert.equal(group.metric_impressions.profile_clicks,10000);
  assert.deepEqual(group.metric_coverage.attributed_follows,{known_posts:2,eligible_posts:3,fraction:.6667});
  assert.equal(result.growth_comparable_posts,2);assert.equal(result.growth_conclusion,'insufficient');
  assert.equal(result.rankings[0].post_id,'p0');assert.equal(result.ranking_metric,'replies');
  assert.equal(result.rankings.find(r=>r.post_id==='p2').per_1000.attributed_follows,null);
  assert.equal(result.rankings.find(r=>r.post_id==='p3').per_1000.replies,null);
  assert.equal(result.account_daily[0].metrics.net_follows,1000000);
  assert.deepEqual(result.conversion_metrics,GROWTH_METRICS);
});

test('five purposes use the versioned 80/20 baseline and opening examples remain chronological',async()=>{
  assert.equal(CATEGORY_VERSION,2);
  assert.deepEqual(PURPOSES,['ai_news','hot_take','tool_review','life_discussion','project_intro']);
  assert.deepEqual(TYPES.slice(0,5),PURPOSES);
  assert.deepEqual(BASELINE_MIX,{ai_news:30,hot_take:20,tool_review:15,life_discussion:15,project_intro:20});
  assert.ok(['quote','tool_share','question','other'].every(type=>TYPES.includes(type)));
  const f=JSON.parse(await readFile(new URL('./analytics.fixture.json',import.meta.url),'utf8'));
  const result=dashboard(f.posts,f.snapshots,f.account_days,NOW,{provider:'buffer'});
  assert.ok(result.content_types.some(g=>g.label==='other'));
  assert.ok(result.content_types.every(g=>[...PURPOSES,'other'].includes(g.label)));
  const latest=[...result.rankings].sort((a,b)=>b.published_at.localeCompare(a.published_at)||a.post_id.localeCompare(b.post_id));
  assert.deepEqual(result.opening_examples.map(r=>r.post_id),latest.slice(0,10).map(r=>r.post_id));
  assert.equal(result.opening_examples_basis,'latest_published_examples_not_success_templates');
});

test('legacy semantic categories survive while format-based categories remain unknown',async()=>{
  const f=JSON.parse(await readFile(new URL('./analytics.fixture.json',import.meta.url),'utf8'));
  const cases=[
    ...['ai_news','hot_take','tool_review','life_discussion'].map(content_type=>({content_type,label_basis:'editorial_category_v1',expected:content_type,legacy:false})),
    ...['quote','question','tool_share'].map(content_type=>({content_type,label_basis:'offline_fixture',expected:'other',legacy:true})),
    {content_type:'ai_news',label_basis:'format_heuristic_v1_not_manual_category',expected:'other',legacy:true},
    {content_type:'project_intro',label_basis:'editorial_category_v2',expected:'project_intro',legacy:false},
    {content_type:'other',label_basis:'unclassified_v2',expected:'other',legacy:false},
  ];
  const posts=cases.map((item,index)=>({...f.posts[0],id:'type-'+index,x_id:String(9000+index),content_type:item.content_type,label_basis:item.label_basis,sources_json:'[]',published_at:'2026-10-13T00:00:00.000000+00:00'}));
  const snapshots=posts.map(p=>({id:'snap-'+p.id,post_id:p.id,provider:'csv',source_updated_at:'2026-10-16T00:00:00.000000+00:00',observed_at:'2026-10-17T00:00:00.000000+00:00',metrics_json:'{"impressions":100,"replies":1}'}));
  const result=dashboard(posts,snapshots,[],NOW,{provider:'csv',hours:72});
  for(const [index,item] of cases.entries()){
    const row=result.rankings.find(r=>r.post_id==='type-'+index);
    assert.equal(row.content_type,item.expected);assert.equal(row.legacy_category_unknown,item.legacy);
    assert.equal(row.legacy_content_type,item.legacy?item.content_type:null);
    assert.equal(row.native_quote,null);assert.equal(row.publication_form,'unknown');
    assert.equal(row.per_1000.profile_clicks,null);assert.equal(row.per_1000.attributed_follows,null);
  }
  assert.equal(result.content_types.reduce((count,group)=>count+group.sample_count,0),posts.length);
  assert.equal(result.content_types.find(g=>g.label==='project_intro').sample_count,1);
  assert.equal(result.content_types.find(g=>g.label==='other').sample_count,5);
});

test('native quotes form a separate dimension with explicit evidence and no duplicate category count',async()=>{
  const f=JSON.parse(await readFile(new URL('./analytics.fixture.json',import.meta.url),'utf8'));
  const cases=[
    {content_type:'project_intro',sources:{urls:['https://example.com/project'],publication:{format:'native_quote',quote_id:'2098773920774074715'}},form:'native_quote',native:true,quote:'2098773920774074715'},
    {content_type:'hot_take',sources:{urls:[],publication:{format:'standalone',quote_id:null}},form:'standalone',native:false,quote:null},
    {content_type:'quote',sources:['https://x.com/user/status/2098773920774074715'],form:'unknown',native:null,quote:null},
    {content_type:'quote',sources:{urls:[],publication:{format:'native_quote',quote_id:'20001'}},form:'native_quote',native:true,quote:'20001'},
    {content_type:'project_intro',sources:{urls:[],publication:{format:'native_quote',quote_id:'0'}},form:'unknown',native:null,quote:null},
    {content_type:'project_intro',sources:{urls:[],publication:{format:'native_quote',quote_id:2098}},form:'unknown',native:null,quote:null},
    {content_type:'project_intro',sources:{urls:[],publication:{format:'standalone',quote_id:'20002'}},form:'unknown',native:null,quote:null},
  ];
  const posts=cases.map((item,index)=>({...f.posts[0],id:'form-'+index,x_id:String(10000+index),content_type:item.content_type,label_basis:'offline_fixture',sources_json:JSON.stringify(item.sources),published_at:'2026-10-13T00:00:00.000000+00:00'}));
  const snapshots=posts.map(p=>({id:'snap-'+p.id,post_id:p.id,provider:'csv',source_updated_at:'2026-10-16T00:00:00.000000+00:00',observed_at:'2026-10-17T00:00:00.000000+00:00',metrics_json:'{"impressions":100,"replies":1}'}));
  const result=dashboard(posts,snapshots,[],NOW,{provider:'csv',hours:72});
  for(const [index,item] of cases.entries()){
    const row=result.rankings.find(r=>r.post_id==='form-'+index);
    assert.equal(row.publication_form,item.form);assert.equal(row.native_quote,item.native);assert.equal(row.quote_id,item.quote);
    assert.deepEqual(row.source_urls,Array.isArray(item.sources)?item.sources:item.sources.urls);
    assert.equal(row.content_type,item.content_type==='quote'?'other':item.content_type);
  }
  assert.equal(result.content_types.reduce((count,group)=>count+group.sample_count,0),posts.length);
  assert.equal(result.publication_forms.reduce((count,group)=>count+group.sample_count,0),posts.length);
  assert.equal(result.content_types.find(g=>g.label==='project_intro').sample_count,4);
  assert.equal(result.content_types.some(g=>g.label==='native_quote'||g.label==='quote'),false);
  assert.equal(result.publication_forms.find(g=>g.label==='native_quote').sample_count,2);
  assert.equal(result.publication_forms.find(g=>g.label==='unknown').sample_count,4);
});

test('an explicit owner relabel replaces legacy category provenance without changing the quote form',async()=>{
  const fixture=JSON.parse(await readFile(new URL('./analytics.fixture.json',import.meta.url),'utf8'));
  const post=fixture.posts.find(p=>JSON.parse(p.sources_json)?.category_legacy?.content_type==='quote');
  assert.ok(post);
  const original=dashboard([post],fixture.snapshots,[],NOW,{provider:'buffer'}).rankings[0];
  assert.equal(original.content_type,'other');assert.equal(original.legacy_content_type,'quote');
  for(const content_type of ['project_intro','other']){
    const w=worker({query:async sql=>{
      if(sql.includes('to_regclass'))return [{installed:'xanalytics.analytics_meta'}];
      if(sql.includes('SELECT version'))return [{version:1}];
      if(sql.includes('SELECT DISTINCT ON'))return [{post_id:post.id,content_type,topic:'owner classification',label_basis:'owner-v2'}];
      if(sql.startsWith('SELECT * FROM analytics_posts'))return [post];
      if(sql.includes('SELECT s.*'))return fixture.snapshots;
      return [];
    }});
    const result=await (await w.app.fetch(req(),env)).json(),row=result.report.rankings[0];
    assert.equal(row.content_type,content_type);assert.equal(row.legacy_category_unknown,false);assert.equal(row.legacy_content_type,null);
    assert.equal(row.publication_form,'native_quote');assert.equal(row.native_quote,true);assert.equal(row.quote_id,original.quote_id);
    assert.equal(Object.hasOwn(row,'analytics_label_applied'),false);
  }
});
