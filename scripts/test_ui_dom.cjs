/* DOM interaction tests: mocked API, no browser or external service calls. */
"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const {parseHTML}=require(process.env.X_AUTOPOSTER_DOM_MODULE||"linkedom");
const root=path.resolve(__dirname,"..");
const {window}=parseHTML(fs.readFileSync(path.join(root,"xautoposter/web/index.html"),"utf8"));
const doc=window.document;
Object.defineProperty(window.HTMLSelectElement.prototype,"value",{
  configurable:true,
  get(){return this.querySelector("option[selected]")?.getAttribute("value")||this.querySelector("option")?.getAttribute("value")||"";},
  set(value){this.querySelectorAll("option").forEach(o=>{
    if(o.getAttribute("value")===String(value))o.setAttribute("selected","");else o.removeAttribute("selected");
  });}
});
let consent=true;
window.confirm=()=>consent;
const clone=value=>JSON.parse(JSON.stringify(value));
const cfg=JSON.parse(fs.readFileSync(path.join(root,"config/settings.json"),"utf8"));
cfg.x_tracking={enabled:false,scope:"币圈、华人博主、互联网趣事",keywords:["币圈","互联网趣事"],watch_accounts:[],...(cfg.x_tracking||{})};
// Begin with a legacy fixed schedule, regardless of the deployment default.
cfg.schedule.mode="fixed";
cfg.schedule.random_seed="dom-only-internal-schedule-seed";
let previewOffset=0,previewAvailable=true;
const plannedDays=[
  {date:"2026-10-12",slots:["00:37","02:08","03:39","05:10","06:41","08:12","09:43","11:14","12:45","14:16","15:47","17:18","18:49","20:20","21:51"]},
  {date:"2026-10-13",slots:["00:51","02:24","03:57","05:30","07:03","08:36","10:09","11:42","13:15","14:48","16:21","17:54","19:27","21:01","22:34"]},
  {date:"2026-10-14",slots:["00:09","01:41","03:13","04:45","06:17","07:49","09:21","10:53","12:25","13:57","15:29","17:01","18:33","20:05","21:37"]}
];
const schedulePreview=()=>previewAvailable?{mode:cfg.schedule.mode,timezone:cfg.schedule.timezone,days:plannedDays.slice(previewOffset,previewOffset+2)}:null;
const measured=()=>({monthly_usd:0.048684*Math.ceil(cfg.schedule.daily_target/5)*30,monthly_with_margin_usd:0.048684*Math.ceil(cfg.schedule.daily_target/5)*30*1.25,active_batches_per_day:Math.ceil(cfg.schedule.daily_target/5),note:"此前模拟样本，新定位尚未实测。"});
const plan={...JSON.parse(fs.readFileSync(path.join(root,"docs/COST_ESTIMATES.json"),"utf8")).four_runs,
  ai_monthly_cap_usd:cfg.ai.budget_limits_enabled===false?null:cfg.ai.monthly_budget_usd};
let csrf="test-only-csrf",revision="revision-1",saveGate=null,nextPendingJob=false,nextPollRunning=false;
const jobs=[],requests=[],failures=new Map();
const injected='<img src=x onerror="alert(1)">';
const previewResult=()=>({
  status:"completed",message:"真实素材预览完成，未发布。",synthetic_material_only:false,
  eligible_news_items:6,selected_topics:2,generated_drafts:2,qualified_posts:2,
  billable_requests_attempted:3,batch_cost_total_usd:0.032816,unresolved_request_count:0,
  finished_at_utc:"2026-10-12T04:30:00Z",
  stages:[{stage:"rank",billing_status:"actual"},{stage:"compose",billing_status:"actual"},{stage:"audit",billing_status:"actual"}],
  news_sources:[{id:"source-safe",title:injected,url:"https://www.odaily.news/news/123"},{id:"source-script",title:"不安全链接",url:"javascript:alert(1)"},{id:"source-http",title:"明文链接",url:"http://example.com/news"},{id:"source-creds",title:"含凭据链接",url:"https://user:password@example.com/news"}],
  preview_posts:[{topic:"真实备选题目",text:injected,quality_score:90,status:"preview_only",source_ids:["source-safe","source-script","source-http","source-creds"],
    media:[{type:"image",url:"https://cdn.example.org/photo.jpg",source_url:"https://www.odaily.news/news/123"},
      {type:"video",url:"javascript:alert(1)",source_url:"https://www.odaily.news/news/123"},
      {type:"image",url:"https://cdn.example.org/private.jpg?token=secret",source_url:"https://www.odaily.news/news/123"}]},
    {topic:"另一条真实备选",text:"一条具体评论，未发布。",quality_score:88,status:"preview_only",source_ids:["source-safe"]}]
});
let latestCandidates={...previewResult(),qualified_posts:1,preview_posts:previewResult().preview_posts.slice(0,1)},nextPreviewResult=null;
let latestTrends={status:"disabled",scope:cfg.x_tracking.scope,observed_at:null,records:[]},trendsGate=null;
const fetch=async(url,options={})=>{
  requests.push({url,options});
  if(failures.has(url)){const failure=failures.get(url);failures.delete(url);throw failure;}
  let status=200,result;
  if(options.method==="POST"&&options.headers["X-Console-Token"]!==csrf){
    return {ok:false,status:403,json:async()=>({error:"csrf"})};
  }
  if(url==="/api/overview")result={config:clone(cfg),plan,revision,csrf,measured_reference:measured(),schedule_preview:schedulePreview()};
  else if(url==="/api/candidates")result={result:latestCandidates};
  else if(url==="/api/trends"){
    result={result:clone(latestTrends)};
    if(trendsGate)await trendsGate;
  }
  else if(url==="/api/doctor")result={
    offline_ready:true,checks:[{state:"passed",message:"本地配置有效。"}],
    note:"只验证本地条件，未连接云端。",network_calls:0
  };
  else if(url==="/api/config"){
    const data=JSON.parse(options.body);
    if(saveGate)await saveGate;
    if(data.revision!==revision){status=409;result={error:"配置已被其他窗口修改。"};}
    else{
      for(const [section,fields] of Object.entries(data.changes))Object.assign(cfg[section],fields);
      revision="revision-"+(requests.length+1);result={config:clone(cfg),plan,revision,measured_reference:measured(),schedule_preview:schedulePreview()};
    }
  }else if(url==="/api/jobs"&&options.method==="POST"){
    const data=JSON.parse(options.body),id="job-"+(jobs.length+1);
    result={
      id,action:data.action,state:nextPendingJob?"queued":"completed",created:1,
      result:data.action==="x_collect"?clone(latestTrends):data.action==="preview"?(nextPreviewResult||previewResult()):data.action==="demo"?{preview:[{text:injected,quality:92,due_at:"2026-10-11T01:09:00Z"}],real_posts:0,billable_calls:0}:
        {simulated_published:140,peak_queue:5,safety_check:true,published_per_day:{"2026-10-12":20}}
    };
    if(data.action==="preview")latestCandidates=result.result;
    nextPreviewResult=null;nextPendingJob=false;jobs.push(result);status=202;
  }else if(url==="/api/jobs"){
    result={jobs:jobs.map(({result,...j})=>({...j,has_result:j.state==="completed"&&!!result}))};
  }else if(url.startsWith("/api/jobs/")){
    result=jobs.find(j=>j.id===url.split("/").pop());
    if(nextPollRunning){result.state="running";result.progress_message=result.action==="x_collect"?"只读工具正在采集 X 原帖…":"AI正在筛选真实选题…";nextPollRunning=false;}
    else result.state="completed";
  }else throw new Error("Unexpected UI request");
  return {ok:status<400,status,json:async()=>clone(result)};
};
const clipboard={writeText:async()=>{}};
const context=vm.createContext({
  document:doc,window,console,fetch,AbortController,Blob,URL,
  navigator:{clipboard},Number,JSON,Date,Object,String,Error,TypeError,
  clearTimeout,setTimeout:(fn,ms)=>{const timer=setTimeout(fn,ms);timer.unref();return timer;}
});
vm.runInContext(fs.readFileSync(path.join(root,"xautoposter/web/app.js"),"utf8"),context);
const flush=()=>new Promise(r=>setTimeout(r,20));
async function click(selector){doc.querySelector(selector).click();await flush();}
function editTarget(value){
  doc.getElementById("daily-target").value=String(value);
  doc.getElementById("settings-form").dispatchEvent(new window.Event("input",{bubbles:true}));
}
function submit(){doc.getElementById("settings-form").dispatchEvent(new window.Event("submit",{cancelable:true,bubbles:true}));}
const configPosts=()=>requests.filter(r=>r.url==="/api/config"&&r.options.method==="POST");
(async()=>{
  const checks=[];
  assert.equal(doc.querySelector(".demo-button").disabled,true);
  assert.equal(doc.querySelector(".preview-button").disabled,true);
  assert.equal(doc.getElementById("collect-trends").disabled,true);
  assert.equal(doc.getElementById("daily-target").disabled,true);checks.push("startup_controls_wait_for_configuration");
  await flush();
  assert.equal(doc.getElementById("model").textContent,"gpt-6.1-sol");checks.push("overview_model_loaded");
  assert.equal(doc.getElementById("schedule-mode").value,"fixed");
  assert.equal(doc.getElementById("slots").children.length,cfg.schedule.slots.length);
  assert.equal(doc.getElementById("settings-slots").required,true);
  assert.equal(doc.getElementById("fixed-slots-field").classList.contains("hidden"),false);
  assert.equal(doc.getElementById("tomorrow-schedule").classList.contains("hidden"),true);checks.push("legacy_fixed_schedule_still_uses_configured_slots");
  assert.match(doc.getElementById("budget-warning").textContent,cfg.ai.budget_limits_enabled===false?/未设置.*金额上限/:/超出预算/);checks.push("budget_mode_visible");
  assert.equal(doc.getElementById("monthly-budget").disabled,cfg.ai.budget_limits_enabled===false);
  assert.equal(doc.getElementById("daily-budget").required,cfg.ai.budget_limits_enabled!==false);checks.push("budget_inputs_follow_enabled_flag");
  assert.match(doc.getElementById("setup-info").textContent,/运营参数已填写/);checks.push("configured_editorial_status_visible");
  assert.equal(doc.getElementById("positioning").textContent,cfg.editorial.positioning);
  assert.match(doc.getElementById("editorial-policy").textContent,/中国政治/);checks.push("editorial_positioning_and_exclusion_visible");
  // The reviewed default is ten posts per day: two measured five-post batches.
  assert.equal(doc.getElementById("reference-cost").textContent,"$2.92");
  assert.match(doc.getElementById("reference-note").textContent,/3.65.*新定位尚未实测/);checks.push("measured_reference_keeps_sample_limitations_visible");
  assert.match(doc.getElementById("reasoning").textContent,/标准档.*推理强度：中/);checks.push("model_tier_and_effort_are_chinese");
  assert.equal(doc.getElementById("draft-count").textContent,"1");
  assert.match(doc.getElementById("drafts").textContent,/真实备选.*发布状态未查询/);
  assert.match(doc.getElementById("candidate-summary").textContent,/已保存的预览结果.*仅供预览/);
  assert.equal(doc.getElementById("drafts").querySelector(".panel-foot span").textContent,"已审核 · 发布状态未查询");checks.push("saved_candidates_do_not_claim_global_unpublished_status");
  assert.match(doc.getElementById("latest-preview-cost").textContent,/0.032816/);checks.push("persisted_real_candidates_loaded_on_start");
  assert.equal(doc.getElementById("drafts").querySelectorAll("img").length,0);
  assert.equal(doc.getElementById("drafts").querySelectorAll(".candidate-sources a").length,1);
  assert.equal(doc.getElementById("drafts").querySelector("a").getAttribute("rel"),"noopener noreferrer");checks.push("source_links_accept_only_https_without_credentials");
  assert(!doc.getElementById("drafts").textContent.includes("演练时段"));checks.push("real_candidates_have_no_fake_schedule");
  assert(!doc.querySelector(".main-footer").textContent.includes("所有操作均为"));checks.push("paid_preview_copy_is_truthful");
  assert.match(doc.getElementById("trends-summary").textContent,/读取接口待连接.*追踪尚未启用/);
  assert.equal(doc.getElementById("trend-count").textContent,"0");
  assert.match(doc.getElementById("trends").textContent,/人工阅读过的资料.*不会充当 X 采样热榜/);
  assert.match(doc.getElementById("tracking-config-state").textContent,/尚未启用/);checks.push("unconnected_tracking_has_no_invented_hot_list");
  const beforeTrendJobs=jobs.length;
  await click(".nav[data-view=trends]");
  assert.equal(doc.getElementById("breadcrumb").textContent,"华语热点");
  assert.equal(doc.getElementById("view-trends").classList.contains("hidden"),false);
  assert.match(doc.getElementById("view-trends").textContent,/不代表 X 全站排名.*事实仍需核验/);
  assert.equal(jobs.length,beforeTrendJobs);checks.push("hot_page_is_read_only_and_labels_observation_pool_limitations");
  latestTrends={status:"missing_credentials",scope:cfg.x_tracking.scope,observed_at:null,records:[]};
  await click("#refresh-trends");
  assert.match(doc.getElementById("trends-summary").textContent,/读取凭据待连接.*本轮缺少 X 读取凭据.*没有采样新原帖/);
  assert.match(doc.getElementById("toast").textContent,/未调用采样接口/);checks.push("refresh_reads_snapshot_without_sampling");
  const trendRecord={id:"1234567890123456789",url:"https://x.com/example/status/1234567890123456789?ref=ignore#ignored",text:injected,author_id:"test-author",author_handle:"example",author_name:injected,created_at:"2026-10-12T02:00:00Z",observed_at:"2026-10-12T04:00:00Z",metrics:{likes:0,reposts:5,replies:null,quotes:"9",views:null},total_interactions:null,velocity_per_hour:null,score:37.8,context_complete:false};
  latestTrends={status:"sampled",scope:injected,observed_at:"2026-10-12T04:00:00Z",records:[trendRecord]};
  await click("#refresh-trends");
  assert.equal(doc.getElementById("trend-count").textContent,"1");
  assert.match(doc.getElementById("trends").textContent,/<img.*@example.*需再次采样.*池内原帖分：37.8/);
  assert.equal(doc.getElementById("trends").querySelectorAll("img").length,0);
  assert.equal(doc.getElementById("trends-summary").querySelectorAll("img").length,0);
  assert.match(doc.getElementById("trends-summary").textContent,/观察范围：<img/);checks.push("real_snapshot_text_and_author_are_inert_and_literal");
  const visibleMetrics=[...doc.querySelectorAll("#trends .trend-metrics strong")].map(el=>el.textContent);
  assert.deepEqual(visibleMetrics,["0","5","未提供","未提供","未提供"]);
  assert.match(doc.getElementById("trends").textContent,/合计互动：未提供.*需再次采样/);checks.push("missing_metrics_and_growth_are_not_fabricated_as_zero");
  const original=doc.getElementById("trends").querySelector("a");
  assert.equal(original.href,"https://x.com/example/status/1234567890123456789");
  assert.equal(original.getAttribute("rel"),"noopener noreferrer");
  assert.equal(vm.runInContext('safeXLink("https://x.com/i/web/status/1234567890123456789").href',context),"https://x.com/i/web/status/1234567890123456789");
  for(const unsafe of ["javascript:alert(1)","http://x.com/example/status/123","https://user:password@x.com/example/status/123","https://x.com.evil.test/example/status/123","https://x.com/example/search","https://x.com:444/example/status/123","https://x.com/i/web/status/0","https://x.com/i/web/status/123/likes"]){
    assert.equal(vm.runInContext("safeXLink("+JSON.stringify(unsafe)+")",context),null);
  }
  checks.push("original_links_require_https_x_status_path_without_credentials_or_port");
  assert.match(doc.getElementById("trends").textContent,/上下文待补/);checks.push("incomplete_context_is_labeled_before_reuse");
  latestTrends={status:"sampled",scope:cfg.x_tracking.scope,observed_at:"2026-10-12T05:00:00Z",records:[{...trendRecord,author_handle:"fallback",author_name:"观察作者",metrics:{likes:15,reposts:5,replies:3,quotes:1,views:100},total_interactions:24,velocity_per_hour:8.25,growth:{interactions_per_hour:8.25},observations:[{observed_at:"2026-10-12T04:00:00Z"},{observed_at:"2026-10-12T05:00:00Z"}],score:44}]};
  await click("#refresh-trends");
  assert.match(doc.getElementById("trends").textContent,/观察作者 · @fallback.*合计互动：24.*互动增长：8.3 \/ 小时/);checks.push("second_snapshot_growth_and_fallback_author_rendered");
  assert.deepEqual([...doc.querySelectorAll("#trends .trend-metrics strong")].map(el=>el.textContent),["15","5","3","1","100"]);
  assert.match(doc.getElementById("trends").textContent,/池内原帖分：44/);checks.push("core_exact_metrics_total_and_score_fields_are_displayed");
  latestTrends.records=[{...trendRecord,metrics:{likes:null,like_count:999,reposts:0,replies:0,quotes:0,views:null},total_interactions:null,interaction_count:999,score:null,heat_score:99}];
  await click("#refresh-trends");
  assert.equal(doc.querySelector("#trends .trend-metrics strong").textContent,"未提供");
  assert.match(doc.getElementById("trends").textContent,/合计互动：未提供.*池内原帖分：未提供/);
  assert(!doc.getElementById("trends").textContent.includes("999"));checks.push("canonical_missing_values_cannot_be_replaced_by_legacy_aliases");
  latestTrends.status="expired";await click("#refresh-trends");
  assert.match(doc.getElementById("trends-summary").textContent,/采样已过期.*不代表当前热度/);
  assert.match(doc.getElementById("trends").textContent,/历史采样/);checks.push("expired_sampling_is_labeled_as_historical");
  latestTrends.records=[];await click("#refresh-trends");
  assert.match(doc.getElementById("trends").textContent,/没有可展示的有效采样.*需要新的采样结果/);
  assert.equal(doc.querySelectorAll("#trends .trend-card").length,0);checks.push("expired_empty_report_does_not_assume_kept_history");
  for(const [status,label] of [["failed","最近采样失败"],["invalid_snapshot","保存记录无效"],["concurrent_run_skipped","本轮采样已跳过"],["duplicate_sample_skipped","重复采样已跳过"]]){
    latestTrends={status,scope:cfg.x_tracking.scope,observed_at:null,records:[trendRecord]};await click("#refresh-trends");
    assert.match(doc.getElementById("trends-summary").textContent,new RegExp(label));
    assert.equal(doc.querySelectorAll("#trends .trend-card").length,0);
  }
  checks.push("failure_invalid_and_skipped_statuses_are_distinct_chinese_states");
  failures.set("/api/trends",new TypeError("offline"));await click("#refresh-trends");
  assert.match(doc.getElementById("trends-summary").textContent,/采样暂不可用/);
  assert.equal(doc.getElementById("trends").querySelectorAll(".trend-card").length,0);
  assert.equal(doc.getElementById("draft-count").textContent,"1");checks.push("tracking_read_failure_clears_current_claim_and_preserves_candidates");
  const historyReadsBefore=requests.filter(r=>r.url==="/api/jobs"&&!r.options.method).length;
  failures.set("/api/trends",new TypeError("independent tracking failure"));await click("#refresh");
  assert.equal(requests.filter(r=>r.url==="/api/jobs"&&!r.options.method).length,historyReadsBefore+1);
  assert.equal(doc.getElementById("draft-count").textContent,"1");checks.push("tracking_failure_does_not_block_job_history_or_candidate_refresh");
  latestTrends={status:"not_sampled",scope:cfg.x_tracking.scope,observed_at:null,records:[]};
  await click("#refresh");
  assert.match(doc.getElementById("trends-summary").textContent,/等待首次采样/);
  latestTrends.status="sampled";await click("#refresh-trends");
  assert.match(doc.getElementById("trends").textContent,/本次没有符合范围/);checks.push("no_snapshot_and_sampled_empty_states_are_distinct");
  let releaseTrends;trendsGate=new Promise(resolve=>{releaseTrends=resolve;});
  latestTrends={status:"stale",scope:cfg.x_tracking.scope,observed_at:"2026-10-11T05:00:00Z",records:[trendRecord]};
  const olderTrends=vm.runInContext("loadTrends()",context);await flush();
  trendsGate=null;latestTrends={status:"sampled",scope:cfg.x_tracking.scope,observed_at:"2026-10-12T06:00:00Z",records:[]};
  await click("#refresh-trends");releaseTrends();await olderTrends;await flush();
  assert.match(doc.getElementById("trends-summary").textContent,/已保存真实采样/);
  assert.equal(doc.getElementById("trend-count").textContent,"0");checks.push("late_tracking_response_cannot_replace_newer_snapshot");
  const topic={topic_id:"topic-evidence",label:injected,record_ids:[trendRecord.id,"not-observed"],independent_authors:2,score:46.5,score_components:{relevance:15,freshness:12,interactions:null,independent_discussion:7,interaction_growth:null,primary_statement:3,novelty:6,discussion_value:3.5},signals:["independent_discussion","malicious-unknown"],discussion_growth:null,history_match:false,tracking_state:"new",eligible:true,reason_codes:[]};
  latestTrends={status:"sampled",manual_preview:true,scope:cfg.x_tracking.scope,observed_at:"2026-10-12T06:00:00Z",records:[trendRecord],topics:[topic],connection:{backend:"twitter_cli",status:"ready",reason:"",checked_at:"2026-10-12T06:00:00Z"}};
  await click("#refresh-trends");
  assert.match(doc.getElementById("trend-topics").textContent,/候选综合分：46.5.*独立讨论者：2.*平台热门：未核验/);
  assert.match(doc.getElementById("trend-topics").textContent,/互动量依据不足，未计分.*互动增长依据不足，未计分/);
  assert.match(doc.getElementById("trend-topics").textContent,/可进入原有选题审核.*不代表已经通过发布/);
  assert.equal(doc.querySelectorAll("#trend-topics img").length,0);
  assert.equal(doc.querySelectorAll("#trend-topics a").length,1);
  assert(!doc.getElementById("trend-topics").textContent.includes("malicious-unknown"));
  assert.match(doc.getElementById("trends-summary").textContent,/Agent Reach \/ twitter-cli.*本机单次只读预览.*未启用定时或发帖.*本机读取条件就绪，联网尚需验证/);
  checks.push("topic_evidence_candidates_are_literal_nullable_and_not_platform_rank");
  latestTrends.records=[{...trendRecord,velocity_per_hour:999}];await click("#refresh-trends");
  assert.match(doc.getElementById("trends").textContent,/互动增长：需再次采样/);
  assert(!doc.getElementById("trends").textContent.includes("999 / 小时"));checks.push("bare_growth_number_does_not_claim_multiple_observations");
  latestTrends.topics=[{...topic,tracking_state:"growing",discussion_growth:{from_observed_at:"2026-10-12T04:00:00Z",to_observed_at:"2026-10-12T06:00:00Z",previous_authors:1,current_authors:2,new_observed_authors:1,interval_minutes:120},signals:["more_observed_authors"]}];
  await click("#refresh-trends");assert.match(doc.getElementById("trend-topics").textContent,/变化中.*观察到新增讨论者.*两次真实观察间新增 1 位作者.*仅限已采集样本/);
  latestTrends.topics=[{...topic,tracking_state:"already_discussed",history_match:true,eligible:false,reason_codes:["already_discussed"]}];
  await click("#refresh-trends");assert.match(doc.getElementById("trend-topics").textContent,/账号已讨论.*仅供观察，当前不提供给内容生成/);checks.push("discussion_growth_and_already_discussed_states_are_distinct");
  latestTrends={...latestTrends,status:"failed",last_success_at:"2026-10-12T06:00:00Z",connection:{backend:"twitter_cli",status:"failed",reason:"rate_limited",checked_at:"2026-10-12T07:00:00Z"}};
  await click("#refresh-trends");
  assert.match(doc.getElementById("trends-summary").textContent,/最近采样失败.*读取连接失败.*读取受限，等待冷却.*保留历史证据.*不代表本轮采集成功/);
  assert.match(doc.getElementById("trend-topics").textContent,/历史候选/);assert.match(doc.getElementById("trends").textContent,/历史采样/);checks.push("collection_failure_can_show_only_explicit_historical_evidence");
  latestTrends={status:"blocked",manual_preview:true,records:[],topics:[],connection:{backend:"twitter_cli",status:"missing_credentials",reason:"missing_credentials",checked_at:"2026-10-12T07:00:00Z"}};
  await click("#refresh-trends");
  assert.equal(doc.querySelectorAll("#trend-topics .topic-card").length,0);
  assert.equal(doc.querySelectorAll("#trends .trend-card").length,0);
  assert.match(doc.getElementById("trends-summary").textContent,/采集尚不可用.*登录态待配置.*尚未配置 X 登录态/);
  latestTrends.connection.reason="private-path-or-token-error";await click("#refresh-trends");
  assert(!doc.getElementById("trends-summary").textContent.includes("private-path-or-token-error"));checks.push("connection_reason_is_a_fixed_chinese_code_not_raw_error");
  latestTrends={status:"connection_unavailable",manual_preview:true,records:[],topics:[],connection:{backend:"agent_reach",status:"ready_unverified",reason:"",online_verified:false,checked_at:"2026-10-12T07:00:00Z"}};
  await click("#refresh-trends");
  assert.match(doc.getElementById("trends-summary").textContent,/读取连接不可用.*本机读取条件就绪，联网尚需验证/);
  assert(!doc.getElementById("trends-summary").textContent.includes("本轮读取成功"));
  latestTrends.connection.status="ok";await click("#refresh-trends");
  assert(!doc.getElementById("trends-summary").textContent.includes("本轮读取成功"));
  latestTrends.connection.online_verified=true;await click("#refresh-trends");
  assert.match(doc.getElementById("trends-summary").textContent,/本轮读取成功/);checks.push("only_ok_with_online_verified_can_claim_read_connection_success");
  for(const [status,label] of [["missing_credentials","读取凭据待连接"],["connection_unavailable","读取连接不可用"],["cooldown_active","等待失败冷却"],["discovery_only","仅取得索引线索"]]){
    latestTrends={status,manual_preview:true,reason:"recent_failure_cooldown",observed_at:"2026-10-12T06:00:00Z",checked_at:"2026-10-12T07:00:00Z",last_success_at:"2026-10-12T06:00:00Z",records:[trendRecord],topics:[{...topic,eligible:true}],connection:{backend:"agent_reach",status:"unavailable",reason:"rate_limited",online_verified:false,checked_at:"2026-10-12T07:00:00Z"},latest_attempt:{status,reason:"recent_failure_cooldown",checked_at:"2026-10-12T07:00:00Z"}};
    await click("#refresh-trends");
    assert.match(doc.getElementById("trends-summary").textContent,new RegExp(label));
    assert.match(doc.getElementById("trends-summary").textContent,/最近尝试：.*最近读取失败，等待冷却/);
    assert.match(doc.getElementById("trend-topics").textContent,/历史候选.*历史证据，当前不提供给内容生成/);
    assert.match(doc.getElementById("trends").textContent,/历史采样/);
    assert(!doc.getElementById("trends-summary").textContent.includes("已保存真实采样"));
  }checks.push("latest_cli_failures_keep_old_evidence_only_with_historical_labels");
  latestTrends={status:"discovery_only",manual_preview:true,observed_at:"2026-10-12T07:00:00Z",records:[],topics:[],discoveries:[{url:"https://twitter.com/example/status/1234567890123456789",title:injected,discovered_at:"2026-10-12T07:00:00Z",source:"public_search_index",evidence_scope:"index_discovery_only"},{url:"javascript:alert(1)",title:"unsafe",discovered_at:"2026-10-12T07:00:00Z",source:"public_search_index",evidence_scope:"index_discovery_only"}],connection:{backend:"agent_reach",status:"ready_unverified",reason:"index_discovery_only",online_verified:false,checked_at:"2026-10-12T07:00:00Z"}};
  await click("#refresh-trends");
  assert.match(doc.getElementById("trends-summary").textContent,/仅取得索引线索.*不能用于评分或内容生成/);
  assert.match(doc.getElementById("trend-discoveries").textContent,/未取得原文.*没有可核验的 X 原帖全文.*不进入候选评分或 AI 内容生成/);
  assert.equal(doc.querySelectorAll("#trend-discoveries img").length,0);
  assert.equal(doc.querySelectorAll("#trend-discoveries a").length,1);
  assert.equal(doc.querySelector("#trend-discoveries a").href,"https://x.com/example/status/1234567890123456789");
  assert.equal(doc.querySelectorAll("#trend-topics .topic-card").length,0);assert.equal(doc.querySelectorAll("#trends .trend-card").length,0);checks.push("index_discoveries_are_inert_safe_links_without_original_or_hot_score");
  latestTrends={status:"failed",records:[],topics:[],discoveries:[]};await click("#refresh-trends");
  assert.equal(doc.getElementById("trend-discoveries").children.length,0);checks.push("failed_refresh_clears_old_discovery_claims");
  const beforeCollectPosts=requests.filter(r=>r.url==="/api/jobs"&&r.options.method==="POST").length;
  const beforeCollectConfig=JSON.stringify(cfg),beforeCollectDrafts=doc.getElementById("drafts").textContent;
  nextPendingJob=true;nextPollRunning=true;await click("#collect-trends");
  assert.equal(doc.getElementById("collect-trends").disabled,true);
  assert.equal(doc.querySelector(".preview-button").disabled,true);
  assert.equal(doc.getElementById("trends-progress").classList.contains("hidden"),false);
  assert.match(doc.getElementById("trends-progress").textContent,/只读工具正在采集 X 原帖/);
  await click("#collect-trends");
  assert.equal(requests.filter(r=>r.url==="/api/jobs"&&r.options.method==="POST").length,beforeCollectPosts+1);
  await new Promise(resolve=>setTimeout(resolve,650));await flush();
  const collectRequest=requests.findLast(r=>r.url==="/api/jobs"&&r.options.method==="POST");
  assert.deepEqual(JSON.parse(collectRequest.options.body),{action:"x_collect",options:{}});
  assert.equal(JSON.stringify(cfg),beforeCollectConfig);assert.equal(doc.getElementById("drafts").textContent,beforeCollectDrafts);
  assert.match(doc.getElementById("toast").textContent,/未调用 AI 或 Buffer.*未启用定时或发帖/);
  assert.equal(doc.getElementById("trends-progress").classList.contains("hidden"),true);
  await click(".nav[data-view=jobs]");assert.match(doc.getElementById("jobs-table").textContent,/X 原帖只读采集/);
  await click("#jobs-table button");assert.equal(doc.getElementById("view-trends").classList.contains("hidden"),false);checks.push("manual_collection_job_is_separate_from_ai_config_and_publishing");
  await click("#doctor");
  assert.match(doc.getElementById("doctor-result").textContent,/本地启动条件通过/);checks.push("offline_doctor_rendered");
  await click(".nav[data-view=settings]");
  assert.equal(doc.getElementById("breadcrumb").textContent,"运营设置");
  editTarget(15);assert.equal(doc.getElementById("save").disabled,false);submit();await flush();
  assert.equal(cfg.schedule.daily_target,15);checks.push("settings_saved_with_revision_and_csrf");
  assert.match(doc.getElementById("save-status").textContent,/提交到 GitHub/);
  const trackingEnabled=cfg.x_tracking.enabled,targetBeforeTracking=cfg.schedule.daily_target,modeBeforeTracking=cfg.schedule.mode;
  doc.getElementById("tracking-keywords").value=" BTC \n互联网趣事\n";
  doc.getElementById("tracking-accounts").value=" @example\nanother_user \n";
  doc.getElementById("settings-form").dispatchEvent(new window.Event("input",{bubbles:true}));submit();await flush();
  const trackingChange=JSON.parse(configPosts().at(-1).options.body).changes.x_tracking;
  assert.deepEqual(trackingChange,{keywords:["BTC","互联网趣事"],watch_accounts:["@example","another_user"]});
  assert.equal(cfg.x_tracking.enabled,trackingEnabled);
  assert.equal(cfg.schedule.daily_target,targetBeforeTracking);assert.equal(cfg.schedule.mode,modeBeforeTracking);
  assert.deepEqual(Object.keys(trackingChange).sort(),["keywords","watch_accounts"]);checks.push("watch_scope_save_contains_no_enable_switch_or_secret_and_keeps_schedule");
  const fixedSlots=clone(cfg.schedule.slots);
  doc.getElementById("schedule-mode").value="random_daily";
  doc.getElementById("schedule-mode").dispatchEvent(new window.Event("change",{bubbles:true}));
  doc.getElementById("settings-form").dispatchEvent(new window.Event("input",{bubbles:true}));
  assert.equal(doc.getElementById("settings-slots").disabled,true);
  assert.equal(doc.getElementById("settings-slots").required,false);
  assert.equal(doc.getElementById("fixed-slots-field").classList.contains("hidden"),true);
  assert.equal(doc.getElementById("random-schedule-note").classList.contains("hidden"),false);checks.push("random_mode_hides_and_disables_fixed_time_input");
  submit();await flush();
  assert.equal(cfg.schedule.mode,"random_daily");
  assert(!Object.hasOwn(JSON.parse(configPosts().at(-1).options.body).changes.schedule,"slots"));
  assert.deepEqual(cfg.schedule.slots,fixedSlots);checks.push("random_schedule_save_omits_preserved_fixed_slots");
  assert.equal(doc.getElementById("schedule-title").textContent,"今日随机发布时间");
  assert.match(doc.getElementById("schedule-info").textContent,/每日计划 15 条.*每日重新随机.*避开整点.*最小间隔 45 分钟/);
  assert.equal(doc.getElementById("slots").children.length,15);
  assert.deepEqual([...doc.getElementById("slots").children].map(s=>s.textContent),plannedDays[0].slots);
  assert.deepEqual([...doc.getElementById("tomorrow-schedule").querySelectorAll(".slot")].map(s=>s.textContent),plannedDays[1].slots);
  assert(!doc.getElementById("slots").textContent.includes(":00"));
  assert(!doc.body.textContent.includes(cfg.schedule.random_seed));checks.push("server_random_today_and_tomorrow_are_displayed_without_internal_seed");
  const beforeDayRefresh=configPosts().length;previewOffset=1;await click("#refresh");
  assert.deepEqual([...doc.getElementById("slots").children].map(s=>s.textContent),plannedDays[1].slots);
  assert.match(doc.getElementById("schedule-date").textContent,/2026-10-13/);
  assert.equal(configPosts().length,beforeDayRefresh);checks.push("next_day_refresh_uses_new_server_plan_without_writes");
  previewAvailable=false;await click("#refresh");
  assert.equal(doc.getElementById("slots").children.length,0);
  assert.match(doc.getElementById("schedule-date").textContent,/等待服务器/);checks.push("missing_random_plan_does_not_show_fixed_slots_as_random");
  previewAvailable=true;await click("#refresh");
  doc.getElementById("schedule-mode").value="fixed";
  doc.getElementById("schedule-mode").dispatchEvent(new window.Event("change",{bubbles:true}));
  doc.getElementById("settings-form").dispatchEvent(new window.Event("input",{bubbles:true}));
  assert.equal(doc.getElementById("settings-slots").disabled,false);
  assert.equal(doc.getElementById("settings-slots").required,true);
  submit();await flush();
  assert.equal(cfg.schedule.mode,"fixed");assert.deepEqual(cfg.schedule.slots,fixedSlots);
  assert.equal(doc.getElementById("slots").children.length,fixedSlots.length);
  assert.equal(doc.getElementById("tomorrow-schedule").classList.contains("hidden"),true);checks.push("switching_back_to_fixed_mode_restores_saved_fixed_times");
  doc.getElementById("blocked-terms").value="加密货币\n明星绯闻";
  doc.getElementById("settings-form").dispatchEvent(new window.Event("input",{bubbles:true}));
  submit();await flush();assert.deepEqual(cfg.editorial.blocked_terms,["加密货币","明星绯闻"]);
  checks.push("operator_exclusions_saved_without_policy_toggle");
  await click(".demo-button");
  assert.equal(doc.getElementById("draft-count").textContent,"1");
  assert.match(doc.getElementById("demo-drafts").textContent,/<img/);
  assert.equal(doc.getElementById("demo-drafts").querySelectorAll("img").length,0);checks.push("untrusted_text_rendered_without_html_execution");
  assert.match(doc.getElementById("demo-drafts").textContent,/虚构演练.*演练时段/);
  assert.equal(doc.getElementById("drafts").querySelectorAll(".real-draft").length,1);checks.push("demo_does_not_replace_real_candidates");
  assert.deepEqual([...doc.querySelectorAll("#drafts .media-links a")].map(link=>link.getAttribute("href")),["https://cdn.example.org/photo.jpg","https://www.odaily.news/news/123"]);
  assert.equal(doc.querySelector("#drafts img,#drafts video"),null);
  assert(requests.every(request=>request.url.startsWith("/api/")));checks.push("source_media_links_are_safe_and_never_load_external_media_automatically");
  nextPendingJob=true;nextPollRunning=true;await click(".preview-button");
  assert.equal(doc.getElementById("candidate-result-title").textContent,"上次预览结果");
  assert.match(doc.getElementById("candidate-progress").textContent,/正在筛选/);
  assert.equal(doc.querySelector(".preview-button").disabled,true);
  await new Promise(resolve=>setTimeout(resolve,650));await flush();
  assert.equal(doc.getElementById("candidate-result-title").textContent,"本批生成完成");checks.push("old_result_marked_previous_while_new_batch_runs");
  const previewRequest=requests.findLast(r=>r.url==="/api/jobs"&&r.options.method==="POST"&&JSON.parse(r.options.body).action==="preview");
  assert.equal(JSON.parse(previewRequest.options.body).options.limit,5);
  assert.equal(doc.getElementById("draft-count").textContent,"2");
  assert.match(doc.getElementById("candidate-summary").textContent,/筛选选题.*撰写草稿.*独立审核/);
  assert.match(doc.getElementById("candidate-summary").textContent,/0.032816/);checks.push("real_batch_generation_shows_passed_posts_stages_and_cost");
  await click("#refresh");assert.equal(doc.getElementById("draft-count").textContent,"2");checks.push("real_candidates_restored_on_refresh_without_generation");
  await click(".nav[data-view=jobs]");assert.match(doc.getElementById("jobs-table").textContent,/已完成/);
  assert.match(doc.getElementById("jobs-table").textContent,/真实备选（AI）/);checks.push("paid_preview_labeled_in_job_history");
  await click("#jobs-table button");checks.push("history_result_lazy_loaded");
  await click(".nav[data-view=overview]");await click("#simulate");
  assert.match(doc.getElementById("sim-result").textContent,/140/);
  assert.equal(doc.querySelectorAll(".bars .bar").length,1);checks.push("simulation_result_rendered");

  // Reproduce the lost-edit race with a genuinely pending save response.
  await click(".nav[data-view=settings]");
  let release;saveGate=new Promise(resolve=>{release=resolve;});
  editTarget(16);submit();await flush();
  const submitted=configPosts().length;submit();await flush();
  assert.equal(configPosts().length,submitted);checks.push("double_save_while_pending_blocked");
  editTarget(17);assert.equal(doc.getElementById("save").disabled,true);
  release();saveGate=null;await flush();
  assert.equal(cfg.schedule.daily_target,16);
  assert.equal(Number(doc.getElementById("daily-target").value),17);
  assert.equal(doc.getElementById("save").disabled,false);
  assert.match(doc.getElementById("save-status").textContent,/还未保存/);checks.push("edits_during_save_preserved");
  submit();await flush();assert.equal(cfg.schedule.daily_target,17);
  assert.equal(doc.getElementById("save").disabled,true);checks.push("preserved_edits_can_be_saved_next");

  const lastRevision=JSON.parse(configPosts().at(-1).options.body).revision;
  editTarget(18);cfg.schedule.daily_target=14;revision="external-edit";
  await click("#refresh");
  assert.equal(Number(doc.getElementById("daily-target").value),18);
  assert.match(doc.getElementById("save-status").textContent,/另一窗口/);checks.push("dirty_refresh_preserves_local_edits");
  submit();await flush();
  assert.notEqual(JSON.parse(configPosts().at(-1).options.body).revision,revision);
  assert.notEqual(lastRevision,revision);
  assert.equal(cfg.schedule.daily_target,14);
  assert.match(doc.getElementById("save-status").textContent,/配置冲突/);checks.push("conflict_does_not_adopt_remote_revision_or_overwrite");
  consent=false;await click("#reload-settings");
  assert.equal(Number(doc.getElementById("daily-target").value),18);checks.push("reload_cancel_preserves_edit");
  consent=true;await click("#reload-settings");
  assert.equal(Number(doc.getElementById("daily-target").value),14);
  assert.equal(doc.getElementById("save").disabled,true);checks.push("explicit_reload_resolves_conflict");

  editTarget(19);failures.set("/api/overview",new TypeError("offline"));
  await click("#refresh");
  assert.equal(doc.getElementById("connection").classList.contains("hidden"),false);
  await click("#retry");
  assert.equal(doc.getElementById("connection").classList.contains("hidden"),true);
  assert.equal(Number(doc.getElementById("daily-target").value),19);checks.push("reconnection_preserves_unsaved_form");

  csrf="rotated-after-server-restart";
  const beforeRestart=configPosts().length;submit();await flush();
  assert.equal(configPosts().length,beforeRestart+1);
  assert.match(doc.getElementById("connection").textContent,/重启/);
  await click("#retry");assert.equal(configPosts().length,beforeRestart+1);
  submit();await flush();assert.equal(cfg.schedule.daily_target,19);checks.push("restart_recovers_csrf_without_automatic_write_retry");

  // A dropped job poll must be recovered by history without creating another job.
  nextPendingJob=true;
  const nextId="job-"+(jobs.length+1);
  failures.set("/api/jobs/"+nextId,new TypeError("disconnected"));
  const beforeJobs=requests.filter(r=>r.url==="/api/jobs"&&r.options.method==="POST").length;
  await click(".demo-button");
  assert.equal(doc.getElementById("connection").classList.contains("hidden"),false);
  await click("#retry");
  assert.equal(requests.filter(r=>r.url==="/api/jobs"&&r.options.method==="POST").length,beforeJobs+1);
  assert.equal(jobs.at(-1).state,"completed");checks.push("job_poll_recovered_from_history_without_resubmit");

  clipboard.writeText=async()=>{throw new Error("permission denied");};
  await click("#drafts button");
  assert.match(doc.getElementById("toast").textContent,/选择文本复制/);checks.push("clipboard_denial_has_manual_fallback");
  nextPreviewResult={...previewResult(),status:"no_selected_topics",message:"没有合格选题。",qualified_posts:0,preview_posts:[],stages:[{stage:"unknown-stage",billing_status:"usage_unconfirmed"}],unresolved_request_count:1};
  await click(".preview-button");
  assert.equal(doc.getElementById("draft-count").textContent,"0");
  assert.match(doc.getElementById("drafts").textContent,/没有通过审核/);
  assert.match(doc.getElementById("candidate-summary").textContent,/其他阶段.*用量待确认/);
  assert(!doc.getElementById("candidate-summary").textContent.includes("no_selected_topics"));checks.push("empty_and_unconfirmed_batch_states_are_chinese");
  latestCandidates=null;await click("#refresh");
  assert.match(doc.getElementById("drafts").textContent,/还没有真实备选/);checks.push("no_saved_batch_has_honest_empty_state");
  assert.equal(doc.querySelectorAll("input[type=password]").length,0);checks.push("no_credential_entry");
  assert(requests.every(r=>!/(live|resume|publish|preflight)/.test(r.url)));checks.push("no_live_route_used");
  assert(requests.filter(r=>r.url==="/api/trends").every(r=>!r.options.method||r.options.method==="GET"));
  assert(requests.every(r=>!/(sample|collect|tracking\/run)/.test(r.url)));
  const explicitCollections=requests.filter(r=>r.url==="/api/jobs"&&r.options.method==="POST"&&JSON.parse(r.options.body).action==="x_collect");
  assert.equal(explicitCollections.length,1);checks.push("only_explicit_manual_job_samples_and_get_refresh_remains_read_only");
  console.log(JSON.stringify({checks:checks.length,passed:checks,external_network_calls:0,scope:"DOM + mock API interaction; not browser visual/CSP or real Mac verification"},null,2));
})().catch(error=>{console.error(error);process.exitCode=1;});
