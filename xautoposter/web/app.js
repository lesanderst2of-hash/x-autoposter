"use strict";
const $ = id => document.getElementById(id);
let overview, dirty=false, saving=false, reloading=false, editVersion=0, activeJob=null, activeJobAction=null;
let toastTimer, pollTimer, pollVersion=0, historyVersion=0, candidatesVersion=0, trendsVersion=0, refreshing=false, candidateResultTitle="";
const titles={overview:"运行概览",drafts:"内容预览",trends:"华语热点",settings:"运营设置",jobs:"任务记录"};
const jobLabels={preview:"真实备选（AI）",demo:"免费模拟预览",simulate:"免费排队演练",x_collect:"X 原帖只读采集"};
const stageLabels={rank:"筛选选题",compose:"撰写草稿",audit:"独立审核",source_collection:"采集素材",credential_read:"读取本机凭据",network_settings:"检查网络",model_verification:"核对模型",local_ledger:"检查费用账本"};
const previewStates={not_started:"尚未开始",completed:"本批生成完成",already_previewed:"显示已保存结果",no_recent_news:"没有合格的新素材",collection_only:"已检查真实素材",no_selected_topics:"没有合格选题",no_valid_drafts:"草稿未通过检查",preview_failed:"生成未完成",budget_or_lock_blocked:"因额度、冷却或任务锁停止",response_unconfirmed:"响应或费用待确认",unresolved_previous_test:"历史费用待确认",previous_preview_incomplete:"上次预览尚未完成",legacy_preview_incomplete:"旧预览需要人工检查"};
const effortLabels={none:"关闭",minimal:"最低",low:"低",medium:"中",high:"高",xhigh:"较高",max:"最高"};
const tierLabels={default:"标准档",standard:"标准档",flex:"灵活档",priority:"优先档",fast:"快速档",ultrafast:"极速档"};

class ApiError extends Error {
  constructor(message,status=0){super(message);this.status=status;}
}
function toast(message){
  $("toast").textContent=message;$("toast").classList.remove("hidden");
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>$("toast").classList.add("hidden"),7000);
}
function connection(message){
  $("connection-message").textContent=message;
  $("connection").classList.toggle("hidden",!message);
}
function friendly(error){
  if(error.name==="AbortError")return "请求超时。操作结果尚未确认，请刷新查看，不要连续重复提交。";
  if(error instanceof ApiError)return error.message;
  return "本地控制台连接中断。保持启动终端打开，再点击重新连接。";
}
function failure(error){
  const message=friendly(error);toast(message);
  if(!(error instanceof ApiError)||error.status===403)connection(message);
}
function controls(){
  document.querySelectorAll(".demo-button,.preview-button,#simulate,#collect-trends").forEach(el=>el.disabled=!overview||!!activeJob);
  $("job-status").classList.toggle("hidden",!activeJob);
  $("candidate-progress").classList.toggle("hidden",!activeJob||activeJobAction!=="preview");
  $("trends-progress").classList.toggle("hidden",!activeJob||activeJobAction!=="x_collect");
  updateCandidateHeading();
  $("save").disabled=!overview||!dirty||saving||reloading;
  $("reload-settings").disabled=!overview||saving||reloading;
  $("export").disabled=!overview;
  $("refresh-trends").disabled=!overview;
  document.querySelectorAll("#settings-form input,#settings-form textarea,#settings-form select").forEach(el=>{
    if(el.id!=="effort")el.disabled=!overview||el.id==="settings-model";
    else if(!overview)el.disabled=true;
  });
  budgetFields();
  scheduleFields();
  $("settings-form").setAttribute("aria-busy",String(saving));
}
function view(name){
  document.querySelectorAll(".view").forEach(el=>el.classList.toggle("hidden",el.id!=="view-"+name));
  document.querySelectorAll(".nav").forEach(el=>{
    const selected=el.dataset.view===name;el.classList.toggle("active",selected);
    if(selected)el.setAttribute("aria-current","page");else el.removeAttribute("aria-current");
  });
  $("breadcrumb").textContent=titles[name];
  if(name==="jobs")loadJobs().catch(failure);
  if(name==="trends")loadTrends().catch(failure);
}
async function api(path,data){
  const controller=new AbortController();const timeout=setTimeout(()=>controller.abort(),10000);
  try{
    const options={signal:controller.signal,credentials:"same-origin",cache:"no-store"};
    if(data!==undefined){
      if(!overview)throw new ApiError("配置尚未加载，请先重新连接。");
      options.method="POST";
      options.headers={"Content-Type":"application/json","X-Console-Token":overview.csrf};
      options.body=JSON.stringify(data);
    }
    const response=await fetch(path,options);
    let result;
    try{result=await response.json();}catch{throw new ApiError("控制台响应不完整，请重新连接。",response.status);}
    if(!response.ok){
      if(response.status===403)throw new ApiError("控制台可能已重启，请重新连接后再手动重试。",403);
      throw new ApiError(result.error||"操作失败，请检查设置。",response.status);
    }
    return result;
  }finally{clearTimeout(timeout);}
}
function text(tag,value,cls){
  const el=document.createElement(tag);el.textContent=value;if(cls)el.className=cls;return el;
}
function money(value){return value===null?"不设额度":"$"+Number(value).toFixed(2);}
function preciseMoney(value){return Number.isFinite(Number(value))?"$"+Number(value).toFixed(6):"待确认";}
function stageName(value){return stageLabels[value]||"其他阶段";}
function jobName(value){return jobLabels[value]||"其他任务";}
function progress(message){
  const value=message||"任务正在后台运行…";
  $("job-progress").textContent=value;$("candidate-progress").textContent=value;
  $("trends-progress").textContent=value;
}
function updateCandidateHeading(){
  const heading=$("candidate-result-title");
  if(heading)heading.textContent=activeJob&&activeJobAction==="preview"?"上次预览结果":candidateResultTitle;
}
function budgetFields(){
  const enabled=$("budget-mode").value==="on";
  ["monthly-budget","daily-budget"].forEach(id=>{
    $(id).disabled=!overview||!enabled;$(id).required=enabled;
  });
}
function scheduleFields(){
  const random=$("schedule-mode").value==="random_daily";
  $("fixed-slots-field").classList.toggle("hidden",random);
  $("settings-slots").disabled=!overview||random;$("settings-slots").required=!random;
  $("random-schedule-note").classList.toggle("hidden",!random);
}
function renderSchedule(c,preview){
  const random=c.schedule.mode==="random_daily";
  const days=random&&preview?.mode==="random_daily"&&Array.isArray(preview.days)?preview.days:[];
  const today=days[0],tomorrow=days[1];
  const slots=random?(Array.isArray(today?.slots)?today.slots:[]):c.schedule.slots;
  const timezone=preview?.timezone||c.schedule.timezone;
  const quietLabel=day=>{
    const quiet=day?.quiet_window;
    return quiet?.duration_minutes===300
      && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(quiet.start)
      && /^(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)$/.test(quiet.end)
      ?"不发帖时段："+quiet.start+"–"+quiet.end+" · 连续 5 小时":"";
  };
  $("schedule-title").textContent=random?"今日随机发布时间":"全天发布时段";
  $("schedule-date").textContent=random?(today?.date?"计划日期："+today.date+" · "+timezone+(quietLabel(today)?" · "+quietLabel(today):""):"正在等待服务器生成今日计划") :"";
  $("schedule-date").classList.toggle("hidden",!random);
  $("schedule-info").textContent=random?"每日计划 "+c.schedule.daily_target+" 条 · 每日重新随机"+(quietLabel(today)?" · 连续 5 小时不发帖":"")+" · 避开整点 · 最小间隔 "+c.schedule.minimum_gap_minutes+" 分钟":"每日 "+c.schedule.slots.length+" 个时段 · 每 "+c.schedule.interval_hours+" 小时补充";
  $("timeline").replaceChildren();$("slots").replaceChildren();
  slots.forEach(slot=>{
    const mark=document.createElement("i");const [h,m]=slot.split(":").map(Number);
    mark.style.left=((h*60+m)/1440*100)+"%";mark.title=slot;
    $("timeline").append(mark);$("slots").append(text("span",slot,"slot"));
  });
  const next=$("tomorrow-schedule");next.replaceChildren();next.classList.toggle("hidden",!random||!tomorrow);
  if(random&&tomorrow){
    next.append(text("p","明日预览 · "+tomorrow.date+" · "+timezone,"fine"));
    if(quietLabel(tomorrow))next.append(text("p",quietLabel(tomorrow),"fine"));
    const nextSlots=text("div","","slots");
    (Array.isArray(tomorrow.slots)?tomorrow.slots:[]).forEach(slot=>nextSlots.append(text("span",slot,"slot")));
    next.append(nextSlots);
  }
}
function fillSettings(c){
  $("topics").value=c.editorial.topics.join("\n");$("audience").value=c.editorial.audience;
  $("persona").value=c.editorial.persona;
  $("blocked-terms").value=(c.editorial.blocked_terms||[]).join("\n");
  if(![...$("language").options].some(o=>o.value===c.editorial.language)){
    const option=document.createElement("option");option.value=c.editorial.language;
    option.textContent="其他语言（"+c.editorial.language+"）";$("language").append(option);
  }
  $("language").value=c.editorial.language;$("daily-target").value=c.schedule.daily_target;
  $("settings-timezone").value=c.schedule.timezone;$("min-quality").value=c.editorial.min_quality_score;
  $("max-candidates").value=c.collection.max_candidates;$("settings-slots").value=c.schedule.slots.join("\n");
  $("schedule-mode").value=c.schedule.mode==="random_daily"?"random_daily":"fixed";
  $("settings-model").value=c.ai.model;$("effort").value=c.ai.reasoning_effort||"low";
  $("effort").disabled=c.ai.model!=="gpt-6.1-sol";
  $("monthly-budget").value=c.ai.monthly_budget_usd;$("daily-budget").value=c.ai.daily_budget_usd;
  $("budget-mode").value=c.ai.budget_limits_enabled===false?"off":"on";budgetFields();scheduleFields();
  $("tracking-keywords").value=(c.x_tracking?.keywords||[]).join("\n");
  $("tracking-accounts").value=(c.x_tracking?.watch_accounts||[]).join("\n");
  $("tracking-config-state").textContent=c.x_tracking?.enabled===true?"观察池已配置。接口与最近采样状态可在“华语热点”查看；本页只保存范围。":"定时 X 追踪尚未启用。可保存观察范围，在“华语热点”明确触发单次只读采集；不会开启定时或发帖。";
}
function renderOverview(data,fill=true){
  overview=data;const c=data.config,p=data.plan;
  $("positioning").textContent=c.editorial.positioning||"填写账号的内容承诺与方向。";
  $("model").textContent=c.ai.model;
  $("reasoning").textContent=(tierLabels[c.ai.service_tier]||"服务档位待确认")+" · "+(c.ai.reasoning_effort?"推理强度："+(effortLabels[c.ai.reasoning_effort]||"待确认"):"非推理模型");
  $("budget").textContent=money(p.ai_monthly_cap_usd);$("target").textContent=c.schedule.daily_target;
  const sources=c.sources.filter(s=>s.enabled).length;$("sources").textContent=sources;
  const pending=[];
  if(!c.editorial.topics.length)pending.push("关注主题");
  if(c.editorial.audience==="填写目标受众")pending.push("目标受众");
  if(!sources)pending.push("信息源");
  $("setup-info").textContent=pending.length?"生成前还需配置："+pending.join("、")+"。也可先运行免费演练。":"运营参数已填写。生成备选使用最近保存的配置；本页不执行发布。";
  $("timezone").textContent=c.schedule.timezone;$("estimate").textContent=money(p.ai_cost_estimate_usd);
  $("cap").textContent=money(p.ai_monthly_cap_usd);
  const ref=data.measured_reference;
  $("reference-cost").textContent=ref?money(ref.monthly_usd):"暂无同模型样本";
  $("reference-note").textContent=ref?"每天 "+ref.active_batches_per_day+" 个满额批次；留 25% 余量约 "+money(ref.monthly_with_margin_usd)+"/月。"+ref.note:"尚无可用参考；不会查询账户账单。";
  $("budget-warning").textContent=p.ai_monthly_cap_usd===null?"未设置 AI 金额上限；费用继续按实际用量记录。":p.ai_cost_estimate_usd>p.ai_monthly_cap_usd?"估算超出预算。系统将减少生成，不能保证达到每日目标。":"当前假设在预算内；实际费用以用量记录为准。";
  document.querySelector(".budget-meter").classList.toggle("hidden",p.ai_monthly_cap_usd===null);
  renderSchedule(c,data.schedule_preview);
  if(fill)fillSettings(c);connection("");controls();
}
async function refresh(){
  if(refreshing)return;refreshing=true;$("refresh").disabled=true;$("retry").disabled=true;
  try{
    const data=await api("/api/overview");
    if(overview&&(dirty||saving)){
      // Keep the old revision: adopting the remote revision would hide a save conflict.
      overview.csrf=data.csrf;connection("");
      const conflict=data.revision!==overview.revision;
      $("save-status").textContent=conflict?"另一窗口已修改配置；你的编辑已保留，请决定是否重新载入。":"当前编辑已保留，刷新没有覆盖未保存内容。";
      toast($("save-status").textContent);
    }else renderOverview(data);
    await loadCandidates();
    try{await loadTrends();}catch(error){failure(error);}
    await loadJobs();
  }finally{refreshing=false;$("refresh").disabled=false;$("retry").disabled=false;controls();}
}
async function loadCandidates(){
  const version=++candidatesVersion,data=await api("/api/candidates");
  if(version!==candidatesVersion)return;
  showCandidates(data?.result??null,true);
}
async function loadTrends(){
  const version=++trendsVersion;
  try{
    const data=await api("/api/trends");
    if(version!==trendsVersion)return;
    showTrends(data?.result??null);
  }catch(error){
    if(version===trendsVersion)showTrends({status:"unavailable"});
    throw error;
  }
}
function snapshotTime(value,fallback="未采样"){
  if(typeof value!=="string"||!value)return fallback;
  const time=new Date(value);
  return Number.isNaN(time.getTime())?fallback:time.toLocaleString("zh-CN",{timeZone:overview?.config.schedule.timezone||"Asia/Shanghai",hour12:false});
}
function nonnegative(value){return typeof value==="number"&&Number.isFinite(value)&&value>=0?value:null;}
function countText(value){const n=nonnegative(value);return n!==null&&Number.isInteger(n)?n.toLocaleString("zh-CN"):"未提供";}
function currentField(record,key,legacy){return Object.hasOwn(record,key)?record[key]:record[legacy];}
function safeXLink(value){
  try{
    const url=new URL(value);
    if(url.protocol!=="https:"||url.username||url.password||url.port||!["x.com","www.x.com"].includes(url.hostname)||!/^\/(?:[A-Za-z0-9_]{1,15}\/status|i\/web\/status)\/[1-9]\d{0,24}\/?$/.test(url.pathname))return null;
    url.search="";url.hash="";
    const link=text("a","查看原帖 ↗","trend-original");link.href=url.href;link.target="_blank";link.rel="noopener noreferrer";return link;
  }catch{return null;}
}
const componentLabels={relevance:"主题相关性",freshness:"新鲜度",interactions:"互动量",independent_discussion:"独立讨论",interaction_growth:"互动增长",primary_statement:"原始发言",novelty:"话题新颖性",discussion_value:"讨论价值"};
const componentLimits={relevance:20,freshness:15,interactions:20,independent_discussion:15,interaction_growth:10,primary_statement:5,novelty:10,discussion_value:5};
const signalLabels={high_observed_interactions:"互动量高",fast_observed_interaction_growth:"互动增长快",independent_discussion:"有独立讨论",more_observed_authors:"观察到新增讨论者",missing_interaction_data:"互动数据不全",growth_not_observed:"需再次真实观察",limited_sample_only:"仅限观察池样本"};
const trackingLabels={new:"新发现",watching:"继续观察",growing:"变化中",already_discussed:"账号已讨论"};
const reasonLabels={irrelevant:"相关性不足",incomplete_original:"原帖正文不完整",insufficient_text:"文字证据不足",advertising:"包含广告推广",already_discussed:"账号已讨论",missing_interaction_data:"互动数据不足",growth_not_observed:"需再次真实观察",single_independent_author:"目前只有一位独立作者",copied_statements_collapsed:"重复表达已合并",heuristic_event_group:"依据原文关联的事件组",unverified_platform_trend:"未验证平台热榜",non_original_statement:"不是原始发言"};
const connectionReasons={missing_credentials:"尚未配置 X 登录态",explicit_credentials_required:"尚未配置 X 登录态",invalid_explicit_credentials:"显式登录态格式无效",tool_missing:"读取工具尚未安装",backend_not_installed:"读取工具尚未安装",backend_unavailable:"读取后端不可用",unsupported_backend_version:"工具版本不受支持",backend_contract_changed:"工具接口已变化",login_required:"需要重新登录 X",authentication_failed:"X 登录态无效",access_denied:"访问未获准",read_endpoint_unavailable:"读取端点不可用",rate_limited:"读取受限，等待冷却",timeout:"读取超时",network_error:"网络连接失败",invalid_response:"返回结构无法确认",output_limit:"返回内容超过安全限制",unsafe_operation:"操作不在只读白名单",resource_limit:"达到单轮资源限制",index_discovery_only:"只有搜索线索，未取得完整原帖",index_backend_unavailable:"公开索引暂不可用",request_failed:"读取失败",unsupported_backend:"后端不受支持",cooldown:"失败冷却中",recent_failure_cooldown:"最近读取失败，等待冷却",disabled:"定时追踪未启用"};
function scoreText(value){const score=nonnegative(value);return score!==null&&score<=100?score.toLocaleString("zh-CN",{maximumFractionDigits:1}):"未提供";}
function verifiedVelocity(record){
  const velocity=nonnegative(record.velocity_per_hour),growth=record.growth,observations=record.observations;
  if(velocity===null||!growth||typeof growth!=="object"||growth.interactions_per_hour!==velocity||!Array.isArray(observations)||observations.length<2)return null;
  const start=Date.parse(observations[0]?.observed_at),end=Date.parse(observations[observations.length-1]?.observed_at);
  return Number.isFinite(start)&&Number.isFinite(end)&&end>start?velocity:null;
}
function showTopics(topics,records,historical){
  const area=$("trend-topics");area.replaceChildren();
  if(!Array.isArray(topics)||!topics.length)return;
  area.append(text("h2","值得继续核对的话题","trend-section-title"),text("p","候选分用于观察池内素材排序，不是平台热度或发布资格；AI 选题和独立审核仍另行执行。","fine"));
  const recordMap=new Map(records.map(record=>[record.id,record]));
  topics.filter(topic=>topic&&typeof topic==="object"&&!Array.isArray(topic)).forEach(topic=>{
    const card=text("article","","panel topic-card"),header=text("div","","panel-heading");
    const state=trackingLabels[topic.tracking_state]||"追踪状态待确认";
    header.append(text("h3",typeof topic.label==="string"?topic.label:"话题名称未提供"),text("span",historical?"历史候选 · "+state:state,"tag"));card.append(header);
    const facts=text("div","","trend-indicators");
    facts.append(text("span","候选综合分："+scoreText(topic.score)),text("span","独立讨论者："+countText(topic.independent_authors)),text("span","平台热门：未核验"));card.append(facts);
    const signals=text("div","","topic-signals");
    (Array.isArray(topic.signals)?topic.signals:[]).forEach(signal=>{if(Object.hasOwn(signalLabels,signal))signals.append(text("span",signalLabels[signal],"tag"));});
    if(topic.history_match===true)signals.append(text("span","账号已讨论","tag"));
    card.append(signals);
    const components=topic.score_components&&typeof topic.score_components==="object"?topic.score_components:{};
    const details=text("details","","topic-scoring"),summary=text("summary","查看评分依据");details.append(summary);
    const scores=text("dl","","topic-components");
    Object.entries(componentLabels).forEach(([key,label])=>{
      const value=nonnegative(components[key]);
      scores.append(text("dt",label),text("dd",value===null||value>componentLimits[key]?"依据不足，未计分":scoreText(value)+" / "+componentLimits[key]+" 分"));
    });details.append(scores,text("p","缺失互动或增长证据保持未知，其他有依据的分项可以形成候选分。独立作者数量只代表实际采集样本。","fine"));card.append(details);
    const growth=topic.discussion_growth;
    if(growth&&typeof growth==="object"&&Number.isInteger(growth.new_observed_authors)&&growth.new_observed_authors>=0&&Date.parse(growth.to_observed_at)>Date.parse(growth.from_observed_at)){
      card.append(text("p","讨论变化：两次真实观察间新增 "+growth.new_observed_authors+" 位作者（仅限已采集样本） · "+snapshotTime(growth.from_observed_at,"时间未提供")+" → "+snapshotTime(growth.to_observed_at,"时间未提供"),"fine"));
    }else card.append(text("p","讨论变化：尚无可比较的两次真实观察。","fine"));
    const reasons=(Array.isArray(topic.reason_codes)?topic.reason_codes:[]).filter(reason=>Object.hasOwn(reasonLabels,reason)).map(reason=>reasonLabels[reason]);
    card.append(text("p",historical?"历史证据，当前不提供给内容生成。":topic.eligible===true?"可进入原有选题审核；不代表已经通过发布检查。":"仅供观察，当前不提供给内容生成。","fine"));
    if(reasons.length)details.append(text("p","判断依据："+reasons.join("；"),"fine"));
    const evidence=text("div","","topic-evidence");
    (Array.isArray(topic.record_ids)?topic.record_ids:[]).forEach(id=>{const link=safeXLink(recordMap.get(id)?.url);if(link){link.textContent="原帖 "+id+" ↗";evidence.append(link);}});card.append(evidence);area.append(card);
  });
}
function showDiscoveries(result,historical){
  const area=$("trend-discoveries");area.replaceChildren();
  if(!result||!Array.isArray(result.discoveries)||!result.discoveries.length)return;
  const items=result.discoveries.filter(item=>item&&typeof item==="object"&&item.source==="public_search_index"&&item.evidence_scope==="index_discovery_only");
  if(!items.length)return;
  const card=text("article","","panel discovery-card");
  card.append(text("h3",historical?"历史索引线索 · 未取得原文":"索引线索 · 未取得原文"),text("p","这些链接只帮助人工发现线索，没有可核验的 X 原帖全文、发布时间或互动数据，不进入候选评分或 AI 内容生成。","fine"));
  items.forEach(item=>{
    const row=text("div","","discovery-row");
    row.append(text("p",typeof item.title==="string"&&item.title?item.title:"索引标题未提供"),text("p","发现时间："+snapshotTime(item.discovered_at,"未提供"),"fine"));
    let link=safeXLink(item.url);
    if(!link&&typeof item.url==="string"){
      try{const parsed=new URL(item.url);if(["twitter.com","www.twitter.com"].includes(parsed.hostname)&&parsed.protocol==="https:"&&!parsed.username&&!parsed.password&&!parsed.port&&!parsed.search&&!parsed.hash){parsed.hostname="x.com";link=safeXLink(parsed.href);}}catch{}
    }
    if(link){link.textContent="人工查看索引指向的链接 ↗";row.append(link);}else row.append(text("p","链接未通过安全检查","fine"));
    card.append(row);
  });area.append(card);
}
function showTrends(result){
  const summary=$("trends-summary"),area=$("trends");summary.replaceChildren();area.replaceChildren();
  const valid=result&&typeof result==="object"&&!Array.isArray(result),status=valid?result.status:"no_snapshot";
  const states={disabled:["读取接口待连接","追踪尚未启用。先设置关键词与观察账号，连接 X 读取接口后再采样。"],missing_credentials:["读取凭据待连接","本轮缺少 X 读取凭据，没有采样新原帖。"],connection_unavailable:["读取连接不可用","本轮未取得新原帖，请检查工具、版本和登录态。"],cooldown_active:["等待失败冷却","最近采集失败，本轮没有重复读取。"],discovery_only:["仅取得索引线索","没有取得可验证的 X 原帖，线索不能用于评分或内容生成。"],not_connected:["读取接口待连接","当前没有可用的 X 读取连接，尚未采样真实原帖。"],not_sampled:["等待首次采样","当前没有已保存的真实采样结果。"],no_snapshot:["等待首次采样","当前没有已保存的真实采样结果。"],sampled:["已保存真实采样","下面展示观察池内的原帖与采样时互动数据。"],expired:["采样已过期","最近采样已过期，互动和排序不代表当前热度。"],stale:["采样已过期","下面是历史采样；互动和排序不代表当前热度。"],failed:["最近采样失败","最近读取未完成，请检查连接与采样记录。"],blocked:["采集尚不可用","本轮没有读取原帖，请检查工具和登录状态。"],cooldown:["等待失败冷却","本轮未重复读取，等待下次安全采集窗口。"],invalid_snapshot:["保存记录无效","已有记录未通过检查，不能作为热点结果展示。"],concurrent_run_skipped:["本轮采样已跳过","已有采样任务占用运行锁，本轮没有重复读取。"],duplicate_sample_skipped:["重复采样已跳过","当前采样窗口已有记录，本轮没有重复读取。"],unavailable:["采样暂不可用","读取未完成或结果不可用，请检查连接与采样记录。"]};
  const state=states[status]||["状态待确认","当前无法确认是否存在有效的真实采样。"];
  const historical=["stale","expired"].includes(status)||(valid&&["failed","blocked","cooldown","missing_credentials","connection_unavailable","cooldown_active","discovery_only","concurrent_run_skipped","duplicate_sample_skipped","not_sampled"].includes(status)&&typeof result.last_success_at==="string"&&Number.isFinite(Date.parse(result.last_success_at)));
  const heading=text("div","","panel-heading");heading.append(text("h3",state[0]),text("span",status==="sampled"?"原帖采样":historical?"历史快照":"待采样","tag"));summary.append(heading);
  summary.append(text("p",state[1],"subtle"));
  const pool=overview?.config.x_tracking||{};
  const scope=valid&&typeof result.scope==="string"?result.scope:pool.scope||"币圈、华人博主、互联网趣事";
  const facts=text("div","","trend-snapshot-info");
  const connectionInfo=valid&&result.connection&&typeof result.connection==="object"?result.connection:{};
  const backendNames={twitter_cli:"Agent Reach / twitter-cli 受限只读采集",agent_reach:"Agent Reach / X 受限只读采集",official_api:"X 官方读取接口"};
  const connectionStates={ready:"本机读取条件就绪，联网尚需验证",ready_unverified:"本机读取条件就绪，联网尚需验证",available:"本机读取条件就绪，联网尚需验证",connected:"本机读取条件就绪，联网尚需验证",ok:connectionInfo.online_verified===true?"本轮读取成功":"本机读取条件就绪，联网尚需验证",missing_credentials:"登录态待配置",unavailable:"读取连接不可用",failed:"读取连接失败",blocked:"读取连接受阻",policy_blocked:"操作被只读规则阻止",invalid_response:"返回结构无法确认",rate_limited:"读取受限",timeout:"读取超时",cooldown:"失败冷却中",not_checked:"连接未验证",disabled:"定时追踪未启用"};
  facts.append(text("p","观察范围："+scope),text("p","最后采样："+snapshotTime(valid?result.observed_at:null)),text("p","数据来源："+(backendNames[connectionInfo.backend]||"X 公开原帖读取接口")));
  if(result?.manual_preview===true)facts.append(text("p","本机单次只读预览；未启用定时或发帖"));
  if(Object.keys(connectionInfo).length){
    facts.append(text("p","连接状态："+(connectionStates[connectionInfo.status]||"待确认")),text("p","连接检查："+snapshotTime(connectionInfo.checked_at,"未检查")));
    if(connectionInfo.reason)facts.append(text("p","原因："+(connectionReasons[connectionInfo.reason]||"状态待确认，请运行只读诊断")));
  }
  if(valid&&result.reason&&result.reason!==connectionInfo.reason)facts.append(text("p","本轮原因："+(connectionReasons[result.reason]||"状态待确认，请运行只读诊断")));
  const attempt=valid&&result.latest_attempt&&typeof result.latest_attempt==="object"?result.latest_attempt:null;
  if(attempt&&Date.parse(attempt.checked_at)>=Date.parse(result.observed_at||result.checked_at||"")){
    const attemptedState=states[attempt.status]?.[0]||"状态待确认";
    facts.append(text("p","最近尝试："+snapshotTime(attempt.checked_at,"未提供")+" · "+attemptedState));
    if(attempt.reason)facts.append(text("p","最近尝试原因："+(connectionReasons[attempt.reason]||"状态待确认，请运行只读诊断")));
  }
  if(historical&&result.last_success_at)facts.append(text("p","保留历史证据："+snapshotTime(result.last_success_at,"时间未提供")+"；不代表本轮采集成功"));
  summary.append(facts);
  const keywords=Array.isArray(pool.keywords)?pool.keywords:[],accounts=Array.isArray(pool.watch_accounts)?pool.watch_accounts:[];
  const filters=text("div","","trend-pool");
  filters.append(text("p",keywords.length?"关键词："+keywords.join("、"):"关键词：尚未设置"),text("p",accounts.length?"观察账号："+accounts.map(a=>String(a).startsWith("@")?a:"@"+a).join("、"):"观察账号：尚未设置"));summary.append(filters);
  const records=valid&&(["sampled","stale","expired"].includes(status)||historical)&&Array.isArray(result.records)?result.records.filter(r=>r&&typeof r==="object"&&!Array.isArray(r)):[];
  showTopics(records.length?result.topics:[],records,historical);
  showDiscoveries(valid&&(["discovery_only","expired","stale"].includes(status)||historical)?result:null,historical);
  $("trend-count").textContent=records.length;
  if(!records.length){
    const empty=text("article","","panel empty");
    empty.append(text("span","↗"),text("h3",status==="sampled"?"本次没有符合范围的原帖":historical?"没有可展示的有效采样":"还没有可展示的真实采样"),text("p",status==="sampled"?"当前观察池没有入选结果，可调整关键词与观察账号。":historical?"需要新的采样结果，才能继续观察当前热度。":"人工阅读过的资料和新闻订阅不会充当 X 采样热榜。"));area.append(empty);return;
  }
  records.forEach((record,index)=>{
    const card=text("article","","panel trend-card"),meta=text("div","","trend-card-meta");
    meta.append(text("span","观察池 "+String(index+1).padStart(2,"0")),text("span",historical?"历史采样":"原帖快照","tag"));card.append(meta);
    const author=record.author&&typeof record.author==="object"?record.author:{};
    const handle=author.handle||record.author_handle,name=author.name||record.author_name;
    const handleText=typeof handle==="string"?(handle.startsWith("@")?handle:"@"+handle):"作者未提供";
    card.append(text("h3",typeof name==="string"&&name?name+" · "+handleText:handleText));
    if(typeof record.title==="string"&&record.title&&record.title!==record.text)card.append(text("p",record.title,"trend-title"));
    card.append(text("p",typeof record.text==="string"?record.text:"原帖正文未提供","trend-body"));
    card.append(text("p","原帖时间："+snapshotTime(record.created_at,"未提供")+" · 采样时间："+snapshotTime(record.observed_at||result.observed_at),"fine"));
    const metrics=record.metrics&&typeof record.metrics==="object"?record.metrics:{};
    const stats=text("div","","trend-metrics");
    [["点赞",currentField(metrics,"likes","like_count")],["转发",currentField(metrics,"reposts","retweet_count")],["回复",currentField(metrics,"replies","reply_count")],["引用",currentField(metrics,"quotes","quote_count")],["浏览",currentField(metrics,"views","view_count")]].forEach(([label,value])=>appendStat(stats,label,countText(value)));card.append(stats);
    const indicators=text("div","","trend-indicators");
    indicators.append(text("span","合计互动："+countText(currentField(record,"total_interactions","interaction_count"))));
    const velocity=verifiedVelocity(record),heat=nonnegative(currentField(record,"score","heat_score"));
    indicators.append(text("span","互动增长："+(velocity===null?"需再次采样":velocity.toLocaleString("zh-CN",{maximumFractionDigits:1})+" / 小时")),text("span","池内原帖分："+(heat===null?"未提供":heat.toLocaleString("zh-CN",{maximumFractionDigits:1}))));card.append(indicators);
    if(record.context_complete===false)card.append(text("p","上下文待补：原帖可能需要结合引用或回复关系阅读。","fine"));
    const foot=text("div","","panel-foot");foot.append(text("span","互动表示关注度，内容事实仍需核验"));
    const link=safeXLink(record.url);foot.append(link||text("span","原帖链接未提供"));card.append(foot);area.append(card);
  });
}
function appendStat(area,label,value){
  const item=text("div",label);item.append(text("strong",value??"—"));area.append(item);
}
function safeSourceLink(source){
  try{
    if(typeof source?.url!=="string"||source.url.length>4096||/[\x00-\x20\x7f\\]/.test(source.url))return null;
    const url=new URL(source.url);
    if(url.protocol!=="https:"||url.username||url.password||url.port&&url.port!=="443")return null;
    const host=url.hostname.toLowerCase();
    if(!host.includes(".")||host.endsWith(".localhost")||host.endsWith(".local")||/^(?:0|10|127)\./.test(host)||/^(?:192\.168|169\.254)\./.test(host)||/^172\.(?:1[6-9]|2\d|3[01])\./.test(host))return null;
    for(const key of url.searchParams.keys())if(/^(?:api[_-]?key|key|access[_-]?token|token|password|secret|signature|x-amz-.+|x-goog-.+)$/i.test(key))return null;
    const link=text("a",source.title||"查看来源");link.href=url.href;
    link.target="_blank";link.rel="noopener noreferrer";return link;
  }catch{return null;}
}
function sourceMedia(post){
  const items=[],seen=new Set(),labels={image:"图片",video:"视频",gif:"动图"};
  for(const item of (Array.isArray(post.media)?post.media.slice(0,16):[])){
    if(!item||!Object.hasOwn(labels,item.type)||seen.has(item.url))continue;
    const link=safeSourceLink({url:item.url,title:"查看"+labels[item.type]+" "+(items.length+1)+" ↗"});
    const source=safeSourceLink({url:item.source_url,title:"素材来源"});
    if(!link||!source)continue;
    seen.add(item.url);items.push({type:item.type,link,source});if(items.length===4)break;
  }
  if(!items.length)return null;
  const block=text("section","","post-media"),heading=text("div","","media-heading");
  const counts=Object.entries(labels).map(([type,label])=>{
    const count=items.filter(item=>item.type===type).length;return count?label+" × "+count:null;
  }).filter(Boolean);
  heading.append(text("strong","来源素材 · "+counts.join("、")),text("span","发布时尝试附上","media-state"));
  const links=text("div","","media-links"),sources=new Map();
  items.forEach(item=>{links.append(item.link);sources.set(item.source.href,item.source);});
  sources.forEach(link=>{link.textContent="素材来源 · "+new URL(link.href).hostname;links.append(link);});
  block.append(heading,links);return block;
}
function copyButton(body,label){
  const button=text("button","复制正文","text-button");button.type="button";
  button.addEventListener("click",async()=>{
    try{await navigator.clipboard.writeText(body);toast("已复制"+label);}
    catch{toast("复制未获浏览器授权，可直接选择文本复制。");}
  });return button;
}
function showCandidates(result,saved=false){
  candidatesVersion++;
  const summary=$("candidate-summary"),area=$("drafts");summary.replaceChildren();area.replaceChildren();
  const valid=result&&typeof result==="object"&&result.synthetic_material_only!==true;
  const drafts=valid&&Array.isArray(result.preview_posts)?result.preview_posts:[];
  $("draft-count").textContent=drafts.length;summary.classList.toggle("hidden",!valid);
  if(valid){
    const heading=text("div","","panel-heading");
    candidateResultTitle=(saved?"已保存的预览结果 · ":"")+(previewStates[result.status]||"结果状态待确认");
    const title=text("h3",candidateResultTitle);title.id="candidate-result-title";
    heading.append(title,text("span","真实素材 · 仅供预览","tag"));summary.append(heading);updateCandidateHeading();
    if(result.message)summary.append(text("p",result.message,"subtle"));
    const stats=text("div","","result-stats");
    [["可筛选素材",result.eligible_news_items],["选中主题",result.selected_topics],["生成草稿",result.generated_drafts],["审核通过",result.qualified_posts??drafts.length]].forEach(([label,value])=>appendStat(stats,label,value));summary.append(stats);
    const fee=result.batch_cost_total_usd??result.cost_or_reserved_upper_bound_usd;
    const knownFee=fee!==null&&fee!==undefined;
    $("latest-preview-cost").textContent=knownFee?"最新备选费用或预留上限 "+preciseMoney(fee):"最新备选费用待确认";
    const cost=text("p",(knownFee?"本批费用或预留上限："+preciseMoney(fee):"本批费用待确认")+" · 本次请求 "+(result.billable_requests_attempted??"—")+" 次","fine");
    if(result.unresolved_request_count>0)cost.append(text("span"," · "+result.unresolved_request_count+" 次用量待确认，不自动重试"));summary.append(cost);
    if(result.finished_at_utc){
      const finished=new Date(result.finished_at_utc);
      if(!Number.isNaN(finished.getTime()))summary.append(text("p","结果时间："+finished.toLocaleString("zh-CN",{timeZone:overview.config.schedule.timezone,hour12:false}),"fine"));
    }
    const stages=text("div","","candidate-stages");
    (Array.isArray(result.stages)?result.stages:[]).forEach(s=>{
      const status=s.billing_status==="usage_unconfirmed"?"用量待确认":"已记录";
      stages.append(text("span",stageName(s.stage)+" · "+status,"tag"));
    });if(stages.childNodes.length)summary.append(stages);
    if(result.failure_stage)summary.append(text("p","停止阶段："+stageName(result.failure_stage),"fine"));
  }else $("latest-preview-cost").textContent="尚无本机真实备选费用记录";
  if(!drafts.length){
    const empty=text("article","","panel empty");
    empty.append(text("span","▤"),text("h3",valid?"本批没有通过审核的备选":"还没有真实备选"),text("p",valid?"未通过或未审核的草稿不会显示；查看上方原因，不会为了凑数量自动重试。":"点击生成一批备选，查看正文、质量分和来源；不会安排或发布帖子。"));area.append(empty);return;
  }
  const sourceMap=new Map((Array.isArray(result.news_sources)?result.news_sources:[]).map(s=>[s.id,s]));
  drafts.forEach((draft,index)=>{
    const card=text("article","","panel draft real-draft"),meta=text("div","","draft-meta");
    meta.append(text("span","真实备选 "+String(index+1).padStart(2,"0")),text("span","质量 "+draft.quality_score,"score"));
    card.append(meta,text("h3",draft.topic||"已审核备选"),text("p",draft.text));
    const sources=text("div","","candidate-sources"),seen=new Set();
    (Array.isArray(draft.source_ids)?draft.source_ids:[]).forEach(id=>{
      const source=sourceMap.get(id);if(!source||seen.has(source.url))return;
      const link=safeSourceLink(source);if(link){seen.add(source.url);sources.append(link);}
    });if(sources.childNodes.length)card.append(text("span","引用来源","source-label"),sources);
    const media=sourceMedia(draft);if(media)card.append(media);
    const foot=text("div","","panel-foot");foot.append(text("span","已审核 · 发布状态未查询"),copyButton(draft.text,"真实备选正文"));card.append(foot);area.append(card);
  });
}
function showDrafts(result){
  const drafts=result.preview||[];$("demo-count").textContent=drafts.length+" 条";$("demo-drafts").replaceChildren();$("demo-section").classList.remove("hidden");
  if(!drafts.length){
    const empty=text("article","","panel empty");
    empty.append(text("h3","本轮没有合格模拟内容"),text("p","当前发布时段或配置限制可能使本轮少生成。"));
    $("demo-drafts").append(empty);return;
  }
  drafts.forEach((d,i)=>{
    const card=text("article","","panel draft"),meta=text("div","","draft-meta");
    meta.append(text("span","虚构演练 / "+String(i+1).padStart(2,"0")),text("span","模拟质量 "+d.quality,"score"));
    card.append(meta,text("p",d.text));const foot=text("div","","panel-foot");
    foot.append(text("span","演练时段："+new Date(d.due_at).toLocaleString("zh-CN",{timeZone:overview.config.schedule.timezone,hour12:false})));
    foot.append(copyButton(d.text,"虚构演练正文"));card.append(foot);$("demo-drafts").append(card);
  });
}
function showSimulation(r){
  const area=$("sim-result");area.replaceChildren();area.classList.remove("hidden");
  const stats=text("div","","result-stats");
  [["模拟发布",r.simulated_published],["峰值队列",r.peak_queue],["真实发布",0],["容量与去重",r.safety_check?"通过":"未通过"]].forEach(([label,value])=>{
    const item=text("div",label);item.append(text("strong",value));stats.append(item);
  });
  area.append(stats);const bars=text("div","","bars");
  Object.entries(r.published_per_day||{}).forEach(([date,n])=>{
    const bar=text("div","","bar");bar.append(text("span",n+" 条"));
    const fill=document.createElement("i");fill.style.height=Math.max(2,n/20*50)+"px";
    bar.append(fill,text("span",date.slice(5)));bars.append(bar);
  });
  area.append(bars,text("p","固定日期虚构演练 · 接口费用 $0 · 不代表真实内容合格率","fine"));
}
async function poll(jobId,version){
  try{
    const job=await api("/api/jobs/"+jobId);
    if(version!==pollVersion||activeJob!==jobId)return;
    activeJobAction=job.action;progress(job.progress_message||jobName(job.action)+"正在后台运行…");
    if(job.state==="queued"||job.state==="running"){
      pollTimer=setTimeout(()=>poll(jobId,version),600);return;
    }
    activeJob=null;activeJobAction=null;controls();
    if(job.state==="failed")throw new ApiError(job.error||"任务失败，请检查配置与任务记录。");
    if(job.action==="x_collect"){view("trends");++trendsVersion;showTrends(job.result);toast("只读采集任务结束；未调用 AI 或 Buffer，未启用定时或发帖");}
    else if(job.action==="preview"){showCandidates(job.result);view("drafts");toast("真实备选任务结束，本页没有执行发布");}
    else if(job.action==="demo"){showDrafts(job.result);view("drafts");toast("免费演练完成，没有真实发布");}
    else{showSimulation(job.result);toast("排队演练完成");}
    await loadJobs();
  }catch(error){
    if(version!==pollVersion)return;
    activeJob=null;activeJobAction=null;controls();failure(error);
  }
}
function trackJob(id,action,message){
  clearTimeout(pollTimer);activeJob=id;activeJobAction=action||activeJobAction;progress(message||jobName(activeJobAction)+"正在后台运行…");pollVersion++;controls();poll(id,pollVersion);
}
async function startJob(action){
  if(!overview)return toast("配置尚未加载，请重新连接。");
  if(activeJob)return;
  activeJob="submitting";activeJobAction=action;progress("正在提交"+jobName(action)+"任务…");controls();
  if(action==="preview")view("drafts");
  if(action==="x_collect")view("trends");
  try{
    const options=action==="simulate"?{profile:$("sim-profile").value,scenario:$("sim-scenario").value,days:Number($("sim-days").value)}:action==="preview"?{limit:5}:{};
    const job=await api("/api/jobs",{action,options});
    if(dirty)toast("任务使用最近保存的配置；当前未保存修改已保留。");
    trackJob(job.id,job.action,job.progress_message);
  }catch(error){activeJob=null;activeJobAction=null;controls();failure(error);}
}
async function loadJobs(){
  const requestVersion=++historyVersion,result=await api("/api/jobs");
  if(requestVersion!==historyVersion)return;
  const table=$("jobs-table");table.replaceChildren();
  if(!result.jobs.length){
    const row=document.createElement("tr"),cell=text("td","当前还没有任务记录","empty-cell");
    cell.colSpan=4;row.append(cell);table.append(row);return;
  }
  const states={queued:"等待中",running:"进行中",completed:"已完成",failed:"失败"};
  result.jobs.forEach(job=>{
    const row=document.createElement("tr");
    row.append(text("td",jobName(job.action)),text("td",new Date(job.created*1000).toLocaleString("zh-CN",{timeZone:overview.config.schedule.timezone,hour12:false})));
    const state=document.createElement("td");state.append(text("span",states[job.state]||"状态待确认","status-tag "+(states[job.state]?job.state:"unknown")));row.append(state);
    const action=document.createElement("td");
    if(job.has_result){
      const button=text("button","查看结果 →","text-button");button.type="button";
      button.addEventListener("click",async()=>{
        try{
          const full=await api("/api/jobs/"+job.id);
          if(job.action==="x_collect"){view("trends");++trendsVersion;showTrends(full.result);}
          else if(job.action==="preview"){showCandidates(full.result,true);view("drafts");}
          else if(job.action==="demo"){showDrafts(full.result);view("drafts");}
          else{showSimulation(full.result);view("overview");$("sim-result").scrollIntoView({behavior:"smooth",block:"center"});}
        }catch(error){failure(error);}
      });
      action.append(button);
    }else action.textContent=job.error||"—";
    row.append(action);table.append(row);
  });
  const running=result.jobs.find(j=>["queued","running"].includes(j.state));
  if(running&&!activeJob)trackJob(running.id,running.action,running.progress_message);
}
function changesFromForm(){
  const lines=id=>$(id).value.split("\n").map(s=>s.trim()).filter(Boolean);
  const changes={
    editorial:{topics:lines("topics"),audience:$("audience").value,language:$("language").value,persona:$("persona").value,min_quality_score:Number($("min-quality").value),blocked_terms:lines("blocked-terms")},
    schedule:{daily_target:Number($("daily-target").value),timezone:$("settings-timezone").value,mode:$("schedule-mode").value},
    collection:{max_candidates:Number($("max-candidates").value)},
    ai:{budget_limits_enabled:$("budget-mode").value==="on",monthly_budget_usd:Number($("monthly-budget").value),daily_budget_usd:Number($("daily-budget").value)},
    x_tracking:{keywords:lines("tracking-keywords"),watch_accounts:lines("tracking-accounts")}
  };
  if(changes.schedule.mode!=="random_daily")changes.schedule.slots=lines("settings-slots");
  if(!$("effort").disabled)changes.ai.reasoning_effort=$("effort").value;
  return changes;
}
document.querySelectorAll(".nav").forEach(el=>el.addEventListener("click",()=>view(el.dataset.view)));
document.querySelectorAll(".settings-button").forEach(el=>el.addEventListener("click",()=>view("settings")));
document.querySelectorAll(".demo-button").forEach(el=>el.addEventListener("click",()=>startJob("demo")));
document.querySelectorAll(".preview-button").forEach(el=>el.addEventListener("click",()=>startJob("preview")));
$("budget-mode").addEventListener("change",budgetFields);
$("schedule-mode").addEventListener("change",scheduleFields);
$("simulate").addEventListener("click",()=>startJob("simulate"));
$("refresh").addEventListener("click",()=>refresh().catch(failure));
$("refresh-trends").addEventListener("click",async()=>{
  $("refresh-trends").disabled=true;
  try{await loadTrends();toast("已读取保存的热点结果；未调用采样接口");}
  catch(error){failure(error);}finally{$("refresh-trends").disabled=!overview;}
});
$("collect-trends").addEventListener("click",()=>startJob("x_collect"));
$("retry").addEventListener("click",()=>refresh().catch(failure));
$("settings-form").addEventListener("input",()=>{
  dirty=true;editVersion++;controls();
  $("save-status").textContent=saving?"正在保存上一版本；新输入的修改将保留。":"有未保存修改";
});
$("settings-form").addEventListener("submit",async event=>{
  event.preventDefault();if(!overview||saving||reloading||!dirty)return;
  const submittedVersion=editVersion,changes=changesFromForm();saving=true;controls();
  $("save-status").textContent="正在保存…";
  try{
    const result=await api("/api/config",{revision:overview.revision,changes});
    const furtherEdits=editVersion!==submittedVersion;
    dirty=furtherEdits;renderOverview({...result,csrf:overview.csrf},!furtherEdits);
    $("save-status").textContent=furtherEdits?"上一版本已保存；你刚输入的新修改还未保存。":"已保存本地配置；云端使用需提交到 GitHub";
    toast(furtherEdits?"保存成功，新输入的内容已保留，请再次保存。":"本地设置已保存");
  }catch(error){
    $("save-status").textContent=error.status===409?"配置冲突：你的修改已保留，请重新载入已保存配置后再编辑。":"结果尚未确认，当前编辑已保留；请刷新核对后再保存。";
    failure(error);
  }finally{saving=false;controls();}
});
$("reload-settings").addEventListener("click",async()=>{
  if(saving||reloading)return;
  if(dirty&&!window.confirm("重新载入会丢弃当前未保存的修改。确认继续吗？"))return;
  const before=editVersion;reloading=true;controls();
  try{
    const data=await api("/api/overview");
    if(before!==editVersion)return toast("载入期间出现新修改，已保留当前编辑，请再试一次。");
    dirty=false;renderOverview(data);$("save-status").textContent="已重新载入最近保存的配置";
    toast("已重新载入本地配置");
  }catch(error){failure(error);}finally{reloading=false;controls();}
});
$("doctor").addEventListener("click",async()=>{
  $("doctor").disabled=true;
  try{
    const result=await api("/api/doctor"),area=$("doctor-result");
    area.replaceChildren(text("strong",result.offline_ready?"本地启动条件通过":"本地启动条件需要修复"));
    const labels={passed:"通过",pending:"待配置",failed:"需修复"};
    result.checks.forEach(check=>area.append(text("p",(labels[check.state]||"待确认")+" · "+check.message,"fine")));
    area.append(text("p",result.note,"fine"));area.classList.remove("hidden");
  }catch(error){failure(error);}finally{$("doctor").disabled=false;}
});
$("export").addEventListener("click",()=>{
  if(!overview)return;
  const blob=new Blob([JSON.stringify(overview.config,null,2)+"\n"],{type:"application/json"}),url=URL.createObjectURL(blob);
  const link=document.createElement("a");link.href=url;link.download="settings.json";link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
  toast(dirty?"已导出最近保存版本，不包含未保存修改。":"已导出配置，文件不包含密钥。");
});
window.addEventListener("beforeunload",event=>{if(dirty){event.preventDefault();event.returnValue="";}});
controls();refresh().catch(failure);
