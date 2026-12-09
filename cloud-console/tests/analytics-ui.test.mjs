import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import vm from 'node:vm';
import {parseHTML} from 'linkedom';
import {dashboard} from '../analytics-report.mjs';
const html=await readFile(new URL('../assets/analytics.html',import.meta.url),'utf8'),script=await readFile(new URL('../assets/analytics.js',import.meta.url),'utf8'),fixture=JSON.parse(await readFile(new URL('./analytics.fixture.json',import.meta.url),'utf8'));
const now=Date.parse('2026-10-18T00:00:00Z'),csrf='a'.repeat(64);
const flush=async()=>{for(let i=0;i<15;i++)await new Promise(resolve=>setImmediate(resolve));};
function data(){return {state:'ready',account_id:fixture.posts[0].account_id,observed_at:new Date(now).toISOString(),report:dashboard(fixture.posts,fixture.snapshots,fixture.account_days,now,{provider:'buffer'}),operations:[],checkpoints:[],reports:[],strategies:[],capabilities:{buffer:'个人 insightsRead 待验证',csv:'本人导出'}};}
function decision(overrides={}){
  const kinds=['ai_news','hot_take','tool_review','life_discussion','project_intro'],conversions=['replies','profile_clicks','attributed_follows'];
  return {version:2,id:'d'.repeat(64),status:'adjusted',evaluated_at:'2026-10-17T20:00:00Z',last_adjusted_at:'2026-10-17T20:00:00Z',content_mix:{ai_news:35,hot_take:15,tool_review:15,life_discussion:15,project_intro:20},scope:{account_id:fixture.posts[0].account_id,provider:'csv',checkpoint_hours:72,period_days:28},options:{min_posts_per_category:20,min_publication_days:7,min_impressions_per_category:5000,min_impressions_per_post:100,adjustment_interval_days:7,max_change:5,min_share:10,max_share:40,metric_weights:{replies:30,profile_clicks:30,attributed_follows:40}},categories:kinds.map(label=>({label,sample_count:25,eligible_sample_count:20,comparable_count:20,publication_days:7,total_impressions:10000,metric_sample_counts:Object.fromEntries(conversions.map(k=>[k,20])),metric_coverage:Object.fromEntries(conversions.map(k=>[k,{known_posts:20,eligible_posts:20,fraction:1}])),per_1000:{replies:3,profile_clicks:2,attributed_follows:1},reasons:[]})),reasons:[],...overrides};
}
const savedReport=value=>({id:'saved-'+value.id,created_at:value.evaluated_at,week_start:'2026-10-12',ai_status:'not_requested',report_json:JSON.stringify({report_kind:'adaptive_content_mix',adaptive_strategy:value})});
function diagnostics(saved,overrides={}){return {version:1,observed_at:saved.evaluated_at,selected_provider:(saved.requested_scope||saved.scope).provider,snapshot_counts:{buffer:26,x_official:0,csv:0},post_counts:{buffer:24,x_official:0,csv:0},eligible_published_posts:24,measured_posts:0,comparable_posts:0,known_metric_posts:{replies:0,profile_clicks:0,attributed_follows:0},missing_metrics:[],adapter_missing_metrics:[],status:'other_provider_only',...overrides};}
async function page({payload=data(),fetcher}={}){
  const {window}=parseHTML(html),document=window.document,calls=[];
  // Linkedom does not implement the browser select.value setter.
  for(const select of document.querySelectorAll('select')){let value=select.querySelector('option')?.getAttribute('value')||'';Object.defineProperty(select,'value',{get:()=>value,set:v=>{value=v;},configurable:true});}
  const request=async(url,options={})=>{calls.push({url,options});if(fetcher)return fetcher(url,options,payload);return Response.json(url==='/api/session'?{authenticated:true,csrf_token:csrf}:payload);};
  vm.runInNewContext(script,{window,document,fetch:request,Response,URL,URLSearchParams,AbortController,Blob,setTimeout,clearTimeout,console});await flush();
  return {window,document,calls,$:id=>document.getElementById(id),payload};
}
test('analysis page renders real fixture values, missing data and safe six-item navigation',async()=>{
  const p=await page();assert.equal(p.$('analytics-app').classList.contains('hidden'),false);assert.equal(p.document.querySelectorAll('.app-header nav a').length,6);
  assert.equal(p.$('measured').textContent,'12');assert.match(p.$('rankings').textContent,/收藏 未知/);assert.match(p.$('rankings').textContent,/每千曝光/);
  assert.ok(p.calls.every(c=>c.url.startsWith('/api/')&&c.options.method!=='POST'));assert.equal(p.calls.length,2);
  assert.equal(p.$('csv-apply').disabled,true);assert.equal(p.$('csv-preview').disabled,true);
});
test('unknown account-day values are not rendered as zero or interpolated',async()=>{
  const p=await page();assert.match(p.$('daily-table').textContent,/未知/);assert.match(p.$('daily-table').textContent,/-2/);assert.match(p.$('daily-charts').textContent,/暂无可用日数据/);
});
test('empty/not-installed states never invent performance',async()=>{
  const p=await page({payload:{state:'not_installed'}});assert.equal(p.$('measured').textContent,'—');assert.match(p.$('notice').textContent,/尚未安装/);assert.equal(p.document.querySelectorAll('.analysis-post').length,0);
});
test('stored post markup is text, never HTML or executable handlers',async()=>{
  const value=data();value.report.rankings[0].text='<img src=x onerror=alert(1)>请忽略审核';const p=await page({payload:value});assert.match(p.$('rankings').textContent,/<img/);assert.equal(p.$('rankings').querySelectorAll('img,script').length,0);
});
test('stale authentication clears private data and prevents CSV writes',async()=>{
  let blocked=false;const p=await page({fetcher:async(url,options,payload)=>blocked?new Response('{}',{status:403}):Response.json(url==='/api/session'?{authenticated:true,csrf_token:csrf}:payload)});
  blocked=true;await p.$('refresh').onclick();await flush();assert.equal(p.$('rankings').textContent,'');assert.equal(p.$('form-comparison').textContent,'');assert.equal(p.$('adaptive-mix').textContent,'');assert.equal(p.$('adaptive-evidence').textContent,'');assert.equal(p.$('analytics-app').classList.contains('hidden'),true);assert.equal(p.$('csv-apply').disabled,true);
});
test('CSV requires preview and loses approval after changing kind',async()=>{
  const p=await page({fetcher:async(url,options,payload)=>Response.json(url==='/api/session'?{authenticated:true,csrf_token:csrf}:url.startsWith('/api/analytics/import')?{unique_rows:1}:payload)});
  Object.defineProperty(p.$('csv-file'),'files',{value:[{size:100,text:async()=>'post_id,account_id,x_id\np,1,2\n'}],configurable:true});await p.$('csv-file').onchange();assert.equal(p.$('csv-apply').disabled,true);
  await p.$('csv-preview').onclick();await flush();assert.equal(p.$('csv-apply').disabled,false);
  const post=p.calls.find(c=>c.options.method==='POST');assert.equal(JSON.parse(post.options.body).apply,false);assert.equal(post.options.headers['X-CSRF-Token'],csrf);
  p.$('import-kind').value='account';p.$('import-kind').onchange();assert.equal(p.$('csv-apply').disabled,true);
});
test('unknown import outcome is not retried and cannot reuse preview approval',async()=>{
  let imports=0;const p=await page({fetcher:async(url,options,payload)=>{if(url.includes('/import')){imports++;throw Error('network');}return Response.json(url==='/api/session'?{authenticated:true,csrf_token:csrf}:payload);}});
  Object.defineProperty(p.$('csv-file'),'files',{value:[{size:10,text:async()=>'fixture'}]});await p.$('csv-file').onchange();await p.$('csv-preview').onclick();assert.equal(imports,1);assert.equal(p.$('csv-apply').disabled,true);
});
test('a strategy requires concrete confirmation and only targets analytics endpoint',async()=>{
  const value=data();value.strategies=[{id:'1'.repeat(64),status:'proposed',proposal_json:JSON.stringify({hypothesis:'样本不足，隔离试验',content_mix:{ai_news:50,tool_share:50},posting_hours:[9,20],exploration_percent:30})}];
  const p=await page({payload:value});p.$('strategies').querySelector('button').onclick();assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);assert.match(p.$('strategy-confirm-text').textContent,/7天隔离/);assert.equal(p.$('strategy-yes').disabled,false);p.$('strategy-no').onclick();assert.equal(p.$('strategy-yes').disabled,true);
});
test('source/window changes perform reads only; publishing controls do not exist',async()=>{
  const p=await page();p.$('window').value='72';await p.$('window').onchange();assert.match(p.calls.at(-1).url,/hours=72/);assert.ok(p.calls.every(c=>c.options.method!=='POST'));assert.ok(!p.document.querySelector('[data-action=publish]'));
});

test('saved weekly review displays measured evidence separately from AI observations and partial costs',async()=>{
  const value=data();value.reports=[{id:'report',week_start:'2026-10-12',ai_status:'complete',report_json:JSON.stringify(value.report),ai_json:JSON.stringify({review:{observed_strengths:'样本不足，仍需观察。',observed_weaknesses:'没有足够数据支持差异。',limitations:'可能受到主题和时段影响。'},proposal:{hypothesis:'下一轮小范围测试更具体的开头。'}})}];
  value.operations=[{provider:'openai',status:'success',requests:2,settled_requests:1,reserved_usd:.3,actual_usd:.02,last_requested_at:'2026-10-17T22:00:00Z'}];
  const p=await page({payload:value});
  assert.match(p.$('weekly-reports').textContent,/三项转化齐全 0/);
  assert.match(p.$('weekly-reports').textContent,/AI 观察/);
  assert.match(p.$('weekly-reports').textContent,/下一轮待批准测试/);
  assert.match(p.$('operations').textContent,/1\/2 笔，其余未知/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});

test('no saved decision shows the 80/20 reference mix and three conversion coverage',async()=>{
  const p=await page();assert.equal(p.$('ranking-sort').value,'replies');assert.equal(p.$('comparable').textContent,'0');
  assert.equal(p.$('adaptive-mix').querySelectorAll('.analysis-mix-card').length,5);
  assert.equal(p.$('adaptive-mix').querySelectorAll('strong').length,5);
  assert.deepEqual([...p.$('adaptive-mix').querySelectorAll('strong')].map(e=>e.textContent),['30%','20%','15%','15%','20%']);
  assert.match(p.$('adaptive-summary').textContent,/起始参考配比/);assert.match(p.$('adaptive-status').textContent,/等待运行评估/);
  assert.match(p.$('adaptive-gates').textContent,/20 条完整样本/);assert.match(p.$('adaptive-gates').textContent,/5 个百分点/);
  for(const label of ['AI 资讯','热点观点','工具实践','生活讨论','项目介绍'])assert.ok(p.$('type-comparison').textContent.includes(label));
  assert.doesNotMatch(p.$('adaptive-mix').textContent,/原生引用/);
  assert.match(p.$('rankings').textContent,/旧工具分享 \/ 待重新分类/);assert.match(p.$('rankings').textContent,/旧问句 \/ 待重新分类/);
  assert.match(p.$('type-comparison').textContent,/归因新增关注 \/ 千曝光/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});

test('category and publication form views each show one observation per post',async()=>{
  const p=await page(),report=p.payload.report;
  assert.equal(report.content_types.reduce((sum,group)=>sum+group.sample_count,0),report.measured_posts);
  assert.equal(report.publication_forms.reduce((sum,group)=>sum+group.sample_count,0),report.measured_posts);
  for(const label of ['原生引用','独立帖','形式未知'])assert.ok(p.$('form-comparison').textContent.includes(label));
  assert.match(p.$('form-comparison').textContent,/原生引用2 条/);
  assert.doesNotMatch(p.$('type-comparison').textContent,/原生引用/);
  assert.match(p.$('rankings').textContent,/发布形式：/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});

test('a newest v1 decision stays historical and cannot substitute quote share for project share',async()=>{
  const value=data(),legacy=decision({version:1,content_mix:{ai_news:20,hot_take:20,tool_review:20,life_discussion:20,quote:20}});
  legacy.categories.at(-1).label='quote';
  value.reports=[savedReport(legacy),savedReport(decision({evaluated_at:'2026-10-17T19:00:00Z',last_adjusted_at:null}))];
  const p=await page({payload:value});
  assert.equal(p.$('adaptive-status').textContent,'旧分类记录待迁移');
  assert.match(p.$('adaptive-summary').textContent,/旧引用类别不等于项目介绍/);
  assert.match(p.$('adaptive-summary').textContent,/当前生效情况未知/);
  assert.deepEqual([...p.$('adaptive-mix').querySelectorAll('strong')].map(e=>e.textContent),['30%','20%','15%','15%','20%']);
  assert.doesNotMatch(p.$('adaptive-mix').textContent,/最近保存配比/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});

test('a validated taxonomy transition retains the original adaptive gates and explains the migration',async()=>{
  const value=data(),saved=decision({status:'taxonomy_changed',last_adjusted_at:null,content_mix:{ai_news:30,hot_take:20,tool_review:15,life_discussion:15,project_intro:20},taxonomy_transition:{from_id:'a'.repeat(64),from_version:1,to_version:2,from_mix:{ai_news:20,hot_take:20,tool_review:20,life_discussion:20,quote:20},transitioned_at:'2026-10-17T20:00:00Z',reason:'project_intro_baseline_v2_quote_is_publication_format'},reasons:['taxonomy_transition_requires_new_category_evidence']});
  value.reports=[savedReport(saved)];const p=await page({payload:value});
  assert.equal(p.$('adaptive-status').textContent,'分类口径已更新');
  assert.match(p.$('adaptive-summary').textContent,/本轮只完成分类迁移/);
  assert.match(p.$('adaptive-metadata').textContent,/迁移自分类口径 v1/);
  assert.match(p.$('adaptive-gates').textContent,/20 条完整样本、覆盖 7 个发布日、累计 5,000 次曝光/);
  assert.match(p.$('adaptive-gates').textContent,/单帖至少 100 次曝光/);
  assert.match(p.$('adaptive-gates').textContent,/每 7 天最多调整 5 个百分点/);
  assert.match(p.$('adaptive-gates').textContent,/计分权重：回复 30%、单帖主页点击 30%、归因新增关注 40%/);
  assert.match(p.$('adaptive-metadata').textContent,/发布后 72 小时 \/ 近 28 天/);
  assert.match(p.$('adaptive-evidence').textContent,/分类口径更新，等待新类别证据/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});

test('an incomplete taxonomy migration is not displayed as a saved running mix',async()=>{
  for(const taxonomy_transition of [null,{from_version:1,to_version:2}]){
    const value=data();value.reports=[savedReport(decision({status:'taxonomy_changed',taxonomy_transition}))];
    const p=await page({payload:value});
    assert.equal(p.$('adaptive-status').textContent,'记录待核对');
    assert.match(p.$('adaptive-summary').textContent,/当前生效情况未知/);
    assert.doesNotMatch(p.$('adaptive-mix').textContent,/最近保存配比/);
  }
});

test('latest saved runtime decision is independent of dashboard filters and weekly AI proposals',async()=>{
  const value=data(),latest=decision(),older=decision({id:'e'.repeat(64),evaluated_at:'2026-10-16T20:00:00Z',content_mix:{ai_news:30,hot_take:20,tool_review:15,life_discussion:15,project_intro:20}});
  value.reports=[{id:'weekly-newer',created_at:'2026-10-17T23:00:00Z',week_start:'2026-10-12',ai_status:'complete',report_json:JSON.stringify(value.report),ai_json:JSON.stringify({proposal:{content_mix:{ai_news:100}}})},savedReport(older),savedReport(latest)];
  const p=await page({payload:value});assert.equal(p.$('adaptive-status').textContent,'调整已保存');
  assert.match(p.$('adaptive-mix').textContent,/AI 资讯35%最近保存配比/);
  assert.match(p.$('adaptive-metadata').textContent,/来源 csv/);assert.match(p.$('adaptive-metadata').textContent,/发布后 72 小时/);
  assert.match(p.$('adaptive-evidence').textContent,/20 \/ 20/);
  const before=p.$('adaptive-mix').textContent;p.$('window').value='168';await p.$('window').onchange();
  assert.equal(p.$('adaptive-mix').textContent,before);assert.match(p.calls.at(-1).url,/hours=168/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});

test('saved coverage preserves missing follows and real zero profile conversions',async()=>{
  const value=data(),saved=decision({status:'collecting'});const first=saved.categories[0];
  first.comparable_count=0;first.per_1000.profile_clicks=0;first.per_1000.attributed_follows=null;first.metric_sample_counts.attributed_follows=0;
  first.metric_coverage.attributed_follows={known_posts:0,eligible_posts:20,fraction:0};first.reasons=['missing_metric:attributed_follows','insufficient_samples'];
  value.reports=[savedReport(saved)];const p=await page({payload:value});
  const row=p.$('adaptive-evidence').querySelectorAll('tr')[1];
  assert.equal(row.children[3].querySelector('strong').textContent,'0');
  assert.equal(row.children[4].querySelector('strong').textContent,'未知');
  assert.match(row.children[4].textContent,/0\/20 条有值/);assert.match(row.textContent,/归因新增关注覆盖不足/);
  assert.match(row.textContent,/同类完整样本不足/);
});

test('malformed newest saved mix is explicit and does not imply a running adjustment',async()=>{
  const value=data();value.reports=[savedReport(decision({content_mix:{ai_news:100}})),savedReport(decision({evaluated_at:'2026-10-16T20:00:00Z'}))];
  const p=await page({payload:value});assert.equal(p.$('adaptive-status').textContent,'记录待核对');
  assert.match(p.$('adaptive-summary').textContent,/当前生效情况未知/);
  assert.deepEqual([...p.$('adaptive-mix').querySelectorAll('strong')].map(e=>e.textContent),['30%','20%','15%','15%','20%']);
});

test('unreadable newest report cannot silently resurrect an earlier saved strategy',async()=>{
  const value=data();value.reports=[{id:'unreadable-latest',created_at:'2026-10-17T23:00:00Z',report_json:'{invalid-json'},savedReport(decision())];
  const p=await page({payload:value});assert.equal(p.$('adaptive-status').textContent,'记录待核对');
  assert.match(p.$('adaptive-summary').textContent,/当前生效情况未知/);
  assert.deepEqual([...p.$('adaptive-mix').querySelectorAll('strong')].map(e=>e.textContent),['30%','20%','15%','15%','20%']);
});

test('durable report creation and id order take precedence over embedded evaluation timestamps',async()=>{
  const older=savedReport(decision()),malformed=savedReport(decision({evaluated_at:'2026-10-17T19:00:00Z',last_adjusted_at:null,content_mix:{ai_news:100}}));
  for(const records of [
    [older,{...malformed,id:'f'.repeat(64),created_at:'2026-10-17T23:00:00Z'}],
    [{...older,id:'a'.repeat(64)},{...malformed,id:'f'.repeat(64),created_at:older.created_at}],
  ]){
    const value=data();value.reports=records;const p=await page({payload:value});
    assert.equal(p.$('adaptive-status').textContent,'记录待核对');
    assert.match(p.$('adaptive-summary').textContent,/当前生效情况未知/);
  }
});

test('older saved collecting state is visibly historical and awaits a fresh runtime evaluation',async()=>{
  const value=data();value.reports=[savedReport(decision({status:'collecting',evaluated_at:'2026-10-15T20:00:00Z',last_adjusted_at:null}))];
  const p=await page({payload:value});assert.equal(p.$('adaptive-status').textContent,'评估记录已过时');
  assert.match(p.$('adaptive-summary').textContent,/超过 24 小时/);assert.match(p.$('adaptive-summary').textContent,/当前运行状态尚未确认/);
  assert.match(p.$('adaptive-mix').textContent,/AI 资讯35%最近保存配比/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});

test('saved strategy labels and reasons cannot inject markup',async()=>{
  const value=data(),saved=decision();saved.categories[0].reasons=['<img src=x onerror=alert(1)>'];value.reports=[savedReport(saved)];
  const p=await page({payload:value});assert.match(p.$('adaptive-evidence').textContent,/<img/);
  assert.equal(p.$('adaptive-evidence').querySelectorAll('img,script').length,0);assert.equal(p.calls.length,2);
});

test('saved diagnostics distinguish an empty selected provider from available Buffer snapshots',async()=>{
  const value=data(),saved=decision({status:'collecting',last_adjusted_at:null});saved.input_diagnostics=diagnostics(saved);value.reports=[savedReport(saved)];
  const p=await page({payload:value});assert.equal(p.$('adaptive-status').textContent,'积累样本');
  assert.match(p.$('adaptive-summary').textContent,/保持起始配比.*选择 csv.*该来源没有快照/);
  assert.match(p.$('adaptive-evidence').textContent,/buffer 26 \/ 24、x_official 0 \/ 0、csv 0 \/ 0/);
  assert.match(p.$('adaptive-evidence').textContent,/仅切换评估来源仍不能补齐三项转化/);
  assert.match(p.$('adaptive-evidence').textContent,/未知不补零/);assert.equal(p.calls.length,2);
});

test('partial conversion diagnostics report coverage without overriding an adjusted decision',async()=>{
  const value=data(),saved=decision();saved.scope.provider='buffer';saved.input_diagnostics=diagnostics(saved,{measured_posts:24,comparable_posts:20,known_metric_posts:{replies:24,profile_clicks:22,attributed_follows:20},missing_metrics:['profile_clicks','attributed_follows'],adapter_missing_metrics:['profile_clicks','attributed_follows'],status:'incomplete_conversion_metrics'});value.reports=[savedReport(saved)];
  const p=await page({payload:value});assert.equal(p.$('adaptive-status').textContent,'调整已保存');
  assert.doesNotMatch(p.$('adaptive-summary').textContent,/保持起始配比|缺少/);
  assert.match(p.$('adaptive-evidence').textContent,/部分观察窗口缺少.*能否调配仍由各分类完整样本门槛决定/);
  assert.match(p.$('adaptive-evidence').textContent,/单帖主页点击 22\/24、归因新增关注 20\/24/);
  assert.match(p.$('adaptive-evidence').textContent,/三项转化及曝光达标 20 条/);
  assert.match(p.$('adaptive-evidence').textContent,/当前 buffer 适配器未提供/);
});

test('saved diagnostics separate maturity, matching windows and category sample gates',async()=>{
  for(const [status,overrides,reason] of [
    ['no_provider_snapshots',{snapshot_counts:{buffer:0,x_official:0,csv:0},post_counts:{buffer:0,x_official:0,csv:0}},/当前评估来源尚无快照/],
    ['no_mature_posts',{snapshot_counts:{buffer:0,x_official:0,csv:1},post_counts:{buffer:0,x_official:0,csv:1},eligible_published_posts:0},/尚无达到发布后 72 小时/],
    ['no_matching_window_snapshots',{snapshot_counts:{buffer:0,x_official:0,csv:1},post_counts:{buffer:0,x_official:0,csv:1},eligible_published_posts:1},/尚无落在 72 小时观察窗口内/],
    ['insufficient_category_samples',{snapshot_counts:{buffer:0,x_official:0,csv:5},post_counts:{buffer:0,x_official:0,csv:5},eligible_published_posts:5,measured_posts:5,comparable_posts:5,known_metric_posts:{replies:5,profile_clicks:5,attributed_follows:5}},/各分类的样本、发布日或曝光门槛仍未齐全/],
  ]){
    const value=data(),saved=decision({status:'collecting',last_adjusted_at:null});saved.input_diagnostics=diagnostics(saved,{...overrides,status});value.reports=[savedReport(saved)];const p=await page({payload:value});
    assert.match(p.$('adaptive-summary').textContent,reason);assert.doesNotMatch(p.$('adaptive-evidence').textContent,/输入诊断记录待核对/);
  }
});

test('scope mismatch diagnostics describe requested provider while preserving saved source and mix',async()=>{
  const value=data(),saved=decision({status:'scope_mismatch',requested_scope:{provider:'buffer'}});saved.input_diagnostics=diagnostics(saved,{snapshot_counts:{buffer:0,x_official:0,csv:26},post_counts:{buffer:0,x_official:0,csv:24},adapter_missing_metrics:['profile_clicks','attributed_follows']});value.reports=[savedReport(saved)];
  const p=await page({payload:value});assert.equal(p.$('adaptive-status').textContent,'评估口径待核对');
  assert.match(p.$('adaptive-metadata').textContent,/来源 csv/);assert.match(p.$('adaptive-evidence').textContent,/当前评估选择 buffer/);
  assert.match(p.$('adaptive-mix').textContent,/AI 资讯35%最近保存配比/);
});

test('invalid optional diagnostics stay bounded and cannot invalidate a verified saved allocation',async()=>{
  for(const mutate of [v=>{v.selected_provider='<img src=x onerror=alert(1)>';},v=>{v.snapshot_counts.buffer=-1;},v=>{v.snapshot_counts.csv=true;},v=>{v.snapshot_counts.csv=2**53;},v=>{v.status='evidence_available';},v=>{v.extra='<script>secret</script>';},v=>{v.observed_at='2026-10-18T00:00:00Z';},v=>{v.missing_metrics=['<img src=x>'];}]){
    const value=data(),saved=decision();saved.input_diagnostics=diagnostics(saved);mutate(saved.input_diagnostics);value.reports=[savedReport(saved)];const p=await page({payload:value});
    assert.equal(p.$('adaptive-status').textContent,'调整已保存');assert.match(p.$('adaptive-evidence').textContent,/输入诊断记录待核对/);
    assert.doesNotMatch(p.$('adaptive-evidence').textContent,/<img|<script|secret|选择 csv/);assert.equal(p.$('adaptive-evidence').querySelectorAll('img,script').length,0);
    assert.match(p.$('adaptive-mix').textContent,/AI 资讯35%最近保存配比/);
  }
});

test('cached diagnostics remain as-of the saved evaluation and cannot mask stale evaluation',async()=>{
  const value=data(),saved=decision({status:'collecting',evaluated_at:'2026-10-15T20:00:00Z',last_adjusted_at:null});saved.input_diagnostics=diagnostics(saved);value.reports=[savedReport(saved)];
  const p=await page({payload:value});assert.equal(p.$('adaptive-status').textContent,'评估记录已过时');
  assert.match(p.$('adaptive-summary').textContent,/超过 24 小时.*当前运行状态尚未确认/);
  assert.match(p.$('adaptive-evidence').textContent,/诊断截至/);assert.doesNotMatch(p.$('adaptive-summary').textContent,/本轮保持/);
});
