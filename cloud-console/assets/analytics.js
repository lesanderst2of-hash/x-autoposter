(() => {
  'use strict';
  const $=id=>document.getElementById(id),PURPOSES=['ai_news','hot_take','tool_review','life_discussion','project_intro'],CONVERSIONS=['replies','profile_clicks','attributed_follows'];
  const BASELINE_MIX={ai_news:30,hot_take:20,tool_review:15,life_discussion:15,project_intro:20};
  const TYPES={ai_news:'AI 资讯',hot_take:'热点观点',tool_review:'工具实践',life_discussion:'生活讨论',project_intro:'项目介绍',quote:'旧引用类别 / 待重新分类',tool_share:'旧工具分享 / 待重新分类',question:'旧问句 / 待重新分类',other:'待重新分类'},FORMS={native_quote:'原生引用',standalone:'独立帖',unknown:'形式未知'},LABELS={impressions:'曝光',likes:'赞',replies:'回复',reposts:'转发',quotes:'引用',bookmarks:'收藏',profile_clicks:'单帖主页点击',attributed_follows:'归因新增关注'},DAY={impressions:'每日曝光',interactions:'每日互动',net_follows:'净增关注',profile_visits:'主页访问'};
  const DECISION_STATUS={collecting:'积累样本',ready:'保持配比',adjusted:'调整已保存',cooldown:'等待下次调整窗口',unchanged_evidence:'证据未更新',insufficient_new_samples:'等待新增样本',scope_mismatch:'评估口径待核对',stale_report:'等待新评估',taxonomy_changed:'分类口径已更新'};
  const templates={posts:'post_id,account_id,x_id,source_updated_at,observed_at,impressions,likes,replies,reposts,quotes,bookmarks,profile_clicks,attributed_follows',account:'account_id,day,observed_at,impressions,interactions,net_follows,profile_visits,followers_total'};
  const state={csrf:null,authenticated:false,request:0,data:null,visible:10,csv:null,previewed:null,busy:false,confirmation:null};
  const node=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;};
  const fmt=value=>value===null||value===undefined?'未知':Number(value).toLocaleString('zh-CN',{maximumFractionDigits:2});
  const localTime=value=>Number.isFinite(Date.parse(value))?new Date(value).toLocaleString('zh-CN'):'未知';
  function record(raw){try{const v=typeof raw==='string'&&raw.length<=1000000?JSON.parse(raw):raw;return v&&typeof v==='object'&&!Array.isArray(v)?v:null;}catch{return null;}}
  function notice(text){$('notice').textContent=text;$('notice').classList.remove('hidden');}
  function controls(){const locked=!state.authenticated||state.busy;for(const id of ['refresh','provider','window','days'])$(id).disabled=locked;$('csv-preview').disabled=locked||!state.csv;$('csv-apply').disabled=locked||!state.csv||state.previewed!==state.csv;$('strategy-yes').disabled=locked||!state.confirmation;}
  function clear(){state.data=null;for(const id of ['rankings','type-comparison','form-comparison','hour-comparison','daily-charts','daily-table','weekly-reports','strategies','operations','capabilities','checkpoint-status','adaptive-mix','adaptive-evidence'])$(id).replaceChildren();for(const id of ['eligible','measured','comparable','confidence','adaptive-status','adaptive-summary','adaptive-metadata','adaptive-gates'])$(id).textContent='—';$('coverage').textContent='缺失值不补零';state.previewed=null;state.confirmation=null;$('strategy-confirm').classList.add('hidden');}
  async function api(path,options={}){
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),12000);
    try{const response=await fetch(path,{credentials:'same-origin',cache:'no-store',redirect:'error',signal:controller.signal,...options});
      if(response.status===401||response.status===403){state.authenticated=false;state.csrf=null;clear();$('analytics-app').classList.add('hidden');$('auth-screen').classList.remove('hidden');throw Error('登录失效，请重新核验。');}
      if(!response.ok)throw Error(options.method==='POST'?'操作未确认，请先刷新核对，不要重复提交。':'暂时无法读取，请刷新核对。');
      return await response.json();
    }finally{clearTimeout(timer);}
  }
  async function load(){const request=++state.request;controls();$('sync-state').textContent='正在读取';
    try{const params=new URLSearchParams({provider:$('provider').value,hours:$('window').value,days:$('days').value});const data=await api('/api/analytics?'+params);
      if(request!==state.request)return;clear();state.data=data;state.visible=10;
      if(data.state!=='ready'){notice(data.state==='not_installed'?'分析私有表尚未安装；现有发帖不受影响。':'分析账号尚未配置；尚未接通任何新数据接口。');$('sync-state').textContent='等待配置';renderAdaptive(data);return;}
      $('notice').classList.add('hidden');$('sync-state').textContent='已读取云端';$('observed-at').textContent=localTime(data.observed_at);render(data);
    }catch(error){if(request===state.request){clear();$('sync-state').textContent='读取失败';notice(error.message);}}
    finally{controls();}
  }
  function chart(rows,key,title){const card=node('article',undefined,'analysis-chart');card.append(node('h3',title));const known=rows.filter(r=>r.metrics[key]!==null);
    if(!known.length){card.append(node('div','暂无可用日数据；未知不补零','empty'));return card;}
    const NS='http://www.w3.org/2000/svg',svg=document.createElementNS(NS,'svg');svg.setAttribute('viewBox','0 0 360 130');svg.setAttribute('role','img');svg.setAttribute('aria-label',title+'，详见下方原始计数表');
    const days=rows.map(r=>Date.parse(r.day+'T00:00:00Z')),start=Math.min(...days),end=Math.max(...days),span=Math.max(1,(end-start)/86400000+1),max=Math.max(1,...known.map(r=>r.metrics[key])),min=Math.min(0,...known.map(r=>r.metrics[key])),scale=90/(max-min),baseline=110+min*scale,width=Math.min(24,320/span*.7);
    const axis=document.createElementNS(NS,'line');for(const [k,v] of Object.entries({x1:15,x2:345,y1:baseline,y2:baseline,stroke:'#dce5dc'}))axis.setAttribute(k,String(v));svg.append(axis);
    for(const r of known){const value=r.metrics[key],rect=document.createElementNS(NS,'rect');rect.setAttribute('x',String(20+(Date.parse(r.day+'T00:00:00Z')-start)/86400000*320/span));rect.setAttribute('width',String(width));rect.setAttribute('height',String(Math.max(value===0?1:0,Math.abs(value)*scale)));rect.setAttribute('y',String(Math.min(baseline,baseline-value*scale)));rect.setAttribute('fill',value<0?'#b47c56':'#4b8561');const tip=document.createElementNS(NS,'title');tip.textContent=r.day+' '+fmt(value);rect.append(tip);svg.append(rect);}
    card.append(svg,node('small',rows[0].day+' — '+rows.at(-1).day+' · 仅显示有数据的日期'));return card;
  }
  function comparison(id,groups,label,{allPurposes=false,heading='分类 / 时段'}={}){
    const host=$(id),available=Array.isArray(groups)?groups:[];
    const displayed=allPurposes?[...PURPOSES.map(key=>available.find(g=>g.label===key)||{label:key,sample_count:0,growth_comparable_count:0,per_1000:{},metric_sample_counts:{}}),...available.filter(g=>!PURPOSES.includes(g.label))]:available;
    if(!displayed.length){host.append(node('p','等待同窗口样本','fine'));return;}
    const table=node('table',undefined,'analysis-conversion-table'),head=node('tr');
    for(const text of [heading,'有快照样本',...CONVERSIONS.map(k=>LABELS[k]+' / 千曝光'),'曝光合计（描述）'])head.append(node('th',text));table.append(head);
    for(const g of displayed){const row=node('tr'),sample=node('td',fmt(g.sample_count)+' 条');
      sample.append(node('small','三项齐全 '+fmt(g.growth_comparable_count)+' 条'));row.append(node('th',label(g.label)),sample);
      for(const metric of CONVERSIONS){const cell=node('td'),count=g.metric_sample_counts?.[metric];cell.append(node('strong',fmt(g.per_1000?.[metric])),node('small',fmt(count??(g.sample_count===0?0:null))+'/'+fmt(g.sample_count)+' 条有值'));row.append(cell);}
      const exposure=node('td',fmt(g.total_impressions));exposure.append(node('small',fmt(g.impression_sample_count??(g.sample_count===0?0:null))+' 条有曝光计数'));row.append(exposure);table.append(row);
    }host.append(table);
    if(allPurposes&&available.some(g=>!PURPOSES.includes(g.label)))host.append(node('p','待重新分类的帖子不参与五类配比。旧引用、工具分享、问句和按形式推断的标签保留在单帖记录中，不能直接当作项目介绍。','fine'));
  }
  function savedDecision(data){
    const records=(data.reports||[]).map(report=>{const parsed=record(report.report_json);return {report,value:parsed?.adaptive_strategy,invalidReport:!parsed||parsed.report_kind==='adaptive_content_mix'&&!Object.hasOwn(parsed,'adaptive_strategy')};}).filter(entry=>entry.invalidReport||entry.value!==undefined);
    const time=entry=>Date.parse(entry.report.created_at)||0;
    records.sort((a,b)=>time(b)-time(a)||(String(a.report.id)<String(b.report.id)?1:String(a.report.id)>String(b.report.id)?-1:0));
    if(!records.length)return null;
    const entry=records[0],value=record(entry.value),mix=value?.content_mix,at=Date.parse(value?.evaluated_at),observed=Date.parse(data.observed_at);
    const transition=value?.taxonomy_transition,oldPurposes=[...PURPOSES.slice(0,4),'quote'];
    const transitionValid=transition==null?value?.status!=='taxonomy_changed':record(transition)&&Object.keys(transition).length===6&&transition.from_version===1&&transition.to_version===2&&/^[a-f0-9]{64}$/.test(transition.from_id||'')&&transition.reason==='project_intro_baseline_v2_quote_is_publication_format'&&Number.isFinite(Date.parse(transition.transitioned_at))&&Date.parse(transition.transitioned_at)<=at&&record(transition.from_mix)&&Object.keys(transition.from_mix).length===5&&oldPurposes.every(k=>Number.isInteger(transition.from_mix[k])&&transition.from_mix[k]>=10&&transition.from_mix[k]<=40)&&Object.values(transition.from_mix).reduce((sum,n)=>sum+n,0)===100;
    const valid=!entry.invalidReport&&value?.version===2&&transitionValid&&/^[a-f0-9]{64}$/.test(value.id||'')&&Object.hasOwn(DECISION_STATUS,value.status)&&Number.isFinite(at)&&(!Number.isFinite(observed)||at<=observed)&&(value.last_adjusted_at===null||Number.isFinite(Date.parse(value.last_adjusted_at))&&Date.parse(value.last_adjusted_at)<=at)&&value.scope?.checkpoint_hours===72&&['buffer','x_official','csv'].includes(value.scope.provider)&&(!data.account_id||value.scope.account_id===data.account_id)&&mix&&Object.keys(mix).length===PURPOSES.length&&PURPOSES.every(k=>Number.isInteger(mix[k])&&mix[k]>=10&&mix[k]<=40)&&Object.values(mix).reduce((sum,n)=>sum+n,0)===100&&Array.isArray(value.categories)&&value.categories.length===5&&PURPOSES.every(k=>value.categories.filter(g=>g?.label===k).length===1);
    return valid?{report:entry.report,value,stale:Number.isFinite(observed)&&observed-at>86400000}:{invalid:true,legacy:value?.version===1};
  }
  function reasonLabel(reason){
    if(typeof reason==='string'&&reason.startsWith('missing_metric:'))return (LABELS[reason.slice(15)]||'转化指标')+'覆盖不足';
    const labels={insufficient_samples:'同类完整样本不足',insufficient_publication_days:'覆盖发布天数不足',insufficient_impressions:'累计曝光不足',no_measured_evidence:'尚无可比较的观测证据',scope_mismatch_requires_explicit_reset:'评估口径变化，需要核对重置',report_older_than_24_hours:'报告超过 24 小时，等待新评估',category_gates_incomplete:'部分分类尚未达到门槛',evidence_already_evaluated:'这批证据已用于评估',weekly_adjustment_cooldown:'尚在每周调整间隔内',fresh_category_samples_required:'等待各类新增完整样本',bounded_mix_unchanged:'本轮维持已有配比',no_material_score_separation:'转化得分差异不足，继续观察',taxonomy_transition_requires_new_category_evidence:'分类口径更新，等待新类别证据'};
    return labels[reason]||'待满足条件：'+String(reason);
  }
  function inputDiagnostics(decision){
    if(!Object.hasOwn(decision,'input_diagnostics'))return null;
    const value=record(decision.input_diagnostics),providers=['buffer','x_official','csv'],adapterMissing={buffer:['profile_clicks','attributed_follows'],x_official:['attributed_follows'],csv:[]};
    const keys=['version','observed_at','selected_provider','snapshot_counts','post_counts','eligible_published_posts','measured_posts','comparable_posts','known_metric_posts','missing_metrics','adapter_missing_metrics','status'];
    const sameKeys=(object,expected)=>record(object)&&Object.keys(object).length===expected.length&&expected.every(k=>Object.hasOwn(object,k));
    const count=n=>Number.isSafeInteger(n)&&n>=0,counts=(object,expected)=>sameKeys(object,expected)&&Object.values(object).every(count),sameList=(actual,expected)=>Array.isArray(actual)&&actual.length===expected.length&&actual.every((v,i)=>v===expected[i]);
    const scope=decision.requested_scope||decision.scope;
    if(!sameKeys(value,keys)||value.version!==1||!providers.includes(value.selected_provider)||value.selected_provider!==scope?.provider||value.observed_at!==decision.evaluated_at||!counts(value.snapshot_counts,providers)||!counts(value.post_counts,providers)||!counts(value.known_metric_posts,CONVERSIONS)||!['eligible_published_posts','measured_posts','comparable_posts'].every(k=>count(value[k])))return {invalid:true};
    if(value.comparable_posts>value.measured_posts||value.measured_posts>value.eligible_published_posts||value.measured_posts>value.post_counts[value.selected_provider]||providers.some(p=>value.post_counts[p]>value.snapshot_counts[p])||CONVERSIONS.some(k=>value.known_metric_posts[k]>value.measured_posts)||!sameList(value.missing_metrics,CONVERSIONS.filter(k=>value.known_metric_posts[k]<value.measured_posts))||!sameList(value.adapter_missing_metrics,adapterMissing[value.selected_provider]))return {invalid:true};
    const expected=!value.snapshot_counts[value.selected_provider]?Object.values(value.snapshot_counts).some(n=>n>0)?'other_provider_only':'no_provider_snapshots':!value.eligible_published_posts?'no_mature_posts':!value.measured_posts?'no_matching_window_snapshots':value.missing_metrics.length?'incomplete_conversion_metrics':decision.status==='collecting'?'insufficient_category_samples':'evidence_available';
    return value.status===expected?value:{invalid:true};
  }
  function diagnosticReason(value){
    const labels={other_provider_only:'当前评估选择 '+value.selected_provider+'，该来源没有快照；同一账号同期已有其他来源快照，不能跨来源拼接。',no_provider_snapshots:'当前评估来源尚无快照，先核对供给与来源。',no_mature_posts:'已有来源快照，尚无达到发布后 72 小时的帖子。',no_matching_window_snapshots:'已有到龄帖子，选定来源尚无落在 72 小时观察窗口内的快照。',incomplete_conversion_metrics:'部分观察窗口缺少 '+value.missing_metrics.map(k=>LABELS[k]).join('、')+'；能否调配仍由各分类完整样本门槛决定。',insufficient_category_samples:'转化指标已有完整观测，各分类的样本、发布日或曝光门槛仍未齐全。',evidence_available:'输入覆盖已记录，是否调整以保存的评估状态与分类门槛为准。'};
    return labels[value.status];
  }
  function renderAdaptive(data){
    const saved=savedDecision(data),decision=saved?.value,mix=decision?.content_mix||BASELINE_MIX;
    $('adaptive-status').textContent=decision?saved.stale?'评估记录已过时':DECISION_STATUS[decision.status]:saved?.legacy?'旧分类记录待迁移':saved?.invalid?'记录待核对':data.state==='ready'?'等待运行评估':'等待配置';
    $('adaptive-summary').textContent=decision?saved.stale?'这份评估已超过 24 小时。下面保留上次保存的配比，等待新的运行评估；当前运行状态尚未确认。':decision.status==='taxonomy_changed'?'服务器已保存新的分类口径与起始配比。本轮只完成分类迁移；旧引用类别没有转换为项目介绍，也没有据此进行表现调配。':'最近一次保存的运行配比。达到同类样本与数据覆盖门槛后，服务器按转化表现逐步调整。':saved?.legacy?'最近的评估属于旧分类口径，只作历史记录；旧引用类别不等于项目介绍。以下显示新类别起始参考配比，当前生效情况未知。':saved?.invalid?'最近的评估记录无法完整核对。以下显示起始参考配比，当前生效情况未知。':'还没有可读取的动态评估记录。起始参考配比为原有内容约 80%、项目介绍 20%；灵活份额先分给工具实践和生活讨论。积累足够的完整转化样本后再调整。';
    for(const kind of PURPOSES){const card=node('article',undefined,'analysis-mix-card');card.append(node('h3',TYPES[kind]),node('strong',fmt(mix[kind])+'%'),node('small',decision?'最近保存配比':'起始参考配比'));$('adaptive-mix').append(card);}
    const options=decision?.options||{},gate=(key,fallback)=>Number.isFinite(options[key])?options[key]:fallback;
    $('adaptive-gates').textContent='每类至少 '+fmt(gate('min_posts_per_category',20))+' 条完整样本、覆盖 '+fmt(gate('min_publication_days',7))+' 个发布日、累计 '+fmt(gate('min_impressions_per_category',5000))+' 次曝光；单帖至少 '+fmt(gate('min_impressions_per_post',100))+' 次曝光，三项转化均有值。每 '+fmt(gate('adjustment_interval_days',7))+' 天最多调整 '+fmt(gate('max_change',5))+' 个百分点，每类保留 '+fmt(gate('min_share',10))+'%–'+fmt(gate('max_share',40))+'%。';
    if(!decision){$('adaptive-metadata').textContent='尚无已保存的评估时间与运行配比。';return;}
    const diagnostics=inputDiagnostics(decision);
    if(diagnostics?.invalid)$('adaptive-evidence').append(node('p','输入诊断记录待核对；保留已核验的配比与评估状态，不据此推断来源或指标覆盖。','fine'));
    else if(diagnostics){
      const reason=diagnosticReason(diagnostics);
      if(!saved.stale&&decision.status==='collecting')$('adaptive-summary').textContent=(decision.last_adjusted_at?'本轮保持上次有效配比。':'本轮保持起始配比。')+reason;
      $('adaptive-evidence').append(node('p',reason,'fine'),node('p','诊断截至 '+localTime(diagnostics.observed_at)+' · 来源快照 / 帖子：'+['buffer','x_official','csv'].map(p=>p+' '+fmt(diagnostics.snapshot_counts[p])+' / '+fmt(diagnostics.post_counts[p])).join('、')+'；到龄 '+fmt(diagnostics.eligible_published_posts)+' 条，当前来源同窗口已观察 '+fmt(diagnostics.measured_posts)+' 条，三项转化及曝光达标 '+fmt(diagnostics.comparable_posts)+' 条。','fine'),node('p','当前来源指标有值：'+CONVERSIONS.map(k=>LABELS[k]+' '+fmt(diagnostics.known_metric_posts[k])+'/'+fmt(diagnostics.measured_posts)).join('、')+'。未知不补零；其他来源快照只用于核对来源，不参与本轮计分。','fine'));
      if(diagnostics.adapter_missing_metrics.length)$('adaptive-evidence').append(node('p','当前 '+diagnostics.selected_provider+' 适配器未提供 '+diagnostics.adapter_missing_metrics.map(k=>LABELS[k]).join('、')+'；更换来源前需核实真实的单帖归因数据，不能用点赞或账号净增关注替代。','fine'));
      else if(diagnostics.status==='other_provider_only'&&diagnostics.snapshot_counts.buffer>0)$('adaptive-evidence').append(node('p','当前 Buffer 适配器未提供单帖主页点击、归因新增关注；仅切换评估来源仍不能补齐三项转化。','fine'));
    }
    $('adaptive-metadata').textContent='评估 '+localTime(decision.evaluated_at)+' · 最近调整 '+(decision.last_adjusted_at?localTime(decision.last_adjusted_at):'尚未调整')+' · 来源 '+decision.scope.provider+' · 发布后 72 小时 / 近 '+fmt(decision.scope.period_days)+' 天 · 分类口径 v2 · 版本 '+decision.id.slice(0,12);
    if(decision.taxonomy_transition?.from_version===1)$('adaptive-metadata').append(node('span',' · 迁移自分类口径 v1，旧配比保留在历史记录'));
    const weights=options.metric_weights;if(weights)$('adaptive-gates').append(node('span',' 计分权重：'+CONVERSIONS.map(k=>LABELS[k]+' '+fmt(weights[k])+'%').join('、')+'。'));
    const table=node('table',undefined,'analysis-conversion-table'),head=node('tr');
    for(const text of ['类别','完整样本 / 门槛',...CONVERSIONS.map(k=>LABELS[k]+' / 千曝光'),'累计曝光 / 发布日','当前门槛'])head.append(node('th',text));table.append(head);
    for(const kind of PURPOSES){const group=decision.categories.find(g=>g.label===kind),row=node('tr'),samples=node('td',fmt(group.comparable_count)+' / '+fmt(gate('min_posts_per_category',20)));
      samples.append(node('small','已观察 '+fmt(group.sample_count)+' 条 · 曝光达标 '+fmt(group.eligible_sample_count)+' 条'));row.append(node('th',TYPES[kind]),samples);
      for(const metric of CONVERSIONS){const cell=node('td'),coverage=group.metric_coverage?.[metric];cell.append(node('strong',fmt(group.per_1000?.[metric])),node('small',fmt(coverage?.known_posts??group.metric_sample_counts?.[metric])+'/'+fmt(coverage?.eligible_posts??group.eligible_sample_count)+' 条有值'));row.append(cell);}
      row.append(node('td',fmt(group.total_impressions)+' / '+fmt(group.publication_days)+' 天'),node('td',Array.isArray(group.reasons)&&group.reasons.length?group.reasons.map(reasonLabel).join('；'):'样本门槛已满足'));table.append(row);
    }$('adaptive-evidence').append(table,node('p','表内显示原始每千曝光转化。服务器计分另外限制单帖影响并做稳健处理；完整样本数与缺失覆盖决定是否允许调配。','fine'));
    if(Array.isArray(decision.reasons)&&decision.reasons.length)$('adaptive-evidence').append(node('p',decision.reasons.map(reasonLabel).join('；'),'fine'));
  }
  function rankings(){const host=$('rankings');host.replaceChildren();const source=state.data?.report?.rankings||[],key=$('ranking-sort').value;
    const value=r=>(key==='impressions'?r.metrics.impressions:r.per_1000[key])??null;const rows=[...source].sort((a,b)=>(value(b)!==null)-(value(a)!==null)||(value(b)||0)-(value(a)||0)||Date.parse(b.published_at)-Date.parse(a.published_at));
    if(!rows.length)host.append(node('p','还没有符合当前来源与观察窗口的快照。可以先导入真实 CSV；不会补造数据。','subtle'));
    for(const [i,r] of rows.slice(0,state.visible).entries()){const card=node('article',undefined,'analysis-post');card.append(node('h3',String(i+1).padStart(2,'0')+' · '+(TYPES[r.content_type]||'待重新分类')+' · '+localTime(r.published_at)));card.append(node('p',r.text));const metrics=node('div',undefined,'analysis-metrics');for(const m of ['impressions','replies','profile_clicks','attributed_follows','likes','reposts','quotes','bookmarks'])metrics.append(node('span',LABELS[m]+' '+fmt(r.metrics[m])));card.append(node('p','每千曝光：回复 '+fmt(r.per_1000.replies)+' · 主页点击 '+fmt(r.per_1000.profile_clicks)+' · 归因新增关注 '+fmt(r.per_1000.attributed_follows),'analysis-conversion-line'),metrics,node('p','实际采样年龄 '+fmt(r.actual_age_hours)+' 小时 · 数据更新 '+localTime(r.source_updated_at),'fine'),node('p','版本 '+r.copy_version+' · 分类依据 '+r.label_basis,'fine'));
      card.append(node('p','发布形式：'+(FORMS[r.publication_form]||FORMS.unknown),'fine'));
      if(r.legacy_category_unknown)card.append(node('p','历史标签：'+(TYPES[r.legacy_content_type]||'按形式推断的旧标签')+'；主要内容目的尚未确认，不参与五类配比。','fine'));
      if(typeof r.x_id==='string'&&/^[1-9][0-9]{0,24}$/.test(r.x_id)){const link=node('a','打开 X 原帖 ↗');link.href='https://x.com/i/web/status/'+r.x_id;link.target='_blank';link.rel='noopener noreferrer';card.append(link);}host.append(card);}
    $('more-posts').classList.toggle('hidden',state.visible>=rows.length);
  }
  function render(data){const r=data.report;$('eligible').textContent=fmt(r.eligible_published_posts);$('measured').textContent=fmt(r.measured_posts);$('comparable').textContent=fmt(r.growth_comparable_posts);$('confidence').textContent=r.growth_conclusion==='descriptive_only'?'描述性观察':'转化样本不足';$('coverage').textContent=CONVERSIONS.map(k=>LABELS[k]+' '+fmt(r.coverage[k])+'/'+fmt(r.measured_posts)).join(' · ');renderAdaptive(data);
    for(const [key,title] of Object.entries(DAY))$('daily-charts').append(chart(r.account_daily,key,title));
    if(r.account_daily.length){const table=node('table'),header=node('tr');for(const text of ['日期',...Object.values(DAY)])header.append(node('th',text));table.append(header);for(const d of r.account_daily){const tr=node('tr');tr.append(node('td',d.day));for(const k of Object.keys(DAY))tr.append(node('td',fmt(d.metrics[k])));table.append(tr);}$('daily-table').append(table);}
    comparison('type-comparison',r.content_types,x=>TYPES[x]||x,{allPurposes:true});comparison('form-comparison',r.publication_forms,x=>FORMS[x]||FORMS.unknown,{heading:'发布形式'});comparison('hour-comparison',r.posting_hours_china,x=>x+' 时');rankings();
    for(const [key,text] of Object.entries(data.capabilities||{})){const row=node('div',undefined,'analysis-capability');row.append(node('b',({buffer:'Buffer Insights',x_official:'X 官方 API',csv:'CSV 导入',profile_visits:'主页访问',follows:'关注转化',adaptive_strategy:'动态策略记录'})[key]||key),node('small',text));$('capabilities').append(row);}
    const statuses={success:'完成',reserved:'结果待核对',unknown:'结果未知，已停止',auth_failed:'鉴权失败，已停止',permission_denied:'权限不足，已停止',rate_limited:'限流，已停止',invalid_response:'身份或数据不符，已停止',budget_blocked:'预算或原发帖余量不足',resolved:'已核对，失败窗口不重开'};
    for(const op of data.operations||[])$('operations').append(node('p',op.provider+' · '+(statuses[op.status]||op.status)+' · '+fmt(op.requests)+' 次 · 保守预留 $'+fmt(op.reserved_usd)+' · 已核实费用 '+(op.actual_usd===null?'未知':'$'+fmt(op.actual_usd))+'（'+fmt(op.settled_requests??0)+'/'+fmt(op.requests)+' 笔，其余未知）'+(op.last_requested_at?' · 最近尝试 '+new Date(op.last_requested_at).toLocaleString('zh-CN'):''),'fine'));
    if(!data.operations?.length)$('operations').append(node('p','分析模块暂无 API 调用记录。查看本页不调用 AI、Buffer 或 X。','fine'));
    $('checkpoint-status').append(node('p',(data.checkpoints||[]).map(c=>c.status+' '+c.count).join(' · ')||'尚未登记观察窗口','fine'));
    if(!data.reports?.length)$('weekly-reports').append(node('p','尚未生成每周报告。免费统计可先运行；付费 AI 解读需另行确认。','fine'));
    for(const report of data.reports||[]){const section=node('article',undefined,'analysis-strategy');section.append(node('h3',report.week_start+' 周 · '+({complete:'AI 建议已保存',not_requested:'免费统计复盘',reserved:'调用结果待核对',stopped:'AI 已停止，需核对'})[report.ai_status]));
      try{const saved=record(report.report_json);section.append(node('p','已测 '+fmt(saved.measured_posts)+' 条 / 三项转化齐全 '+fmt(saved.growth_comparable_posts)+' 条 · '+(saved.growth_conclusion==='descriptive_only'?'仅描述观察关系':'转化样本不足，不确定归因'),'fine'));for(const group of saved.content_types||[])section.append(node('p',(TYPES[group.label]||group.label)+'：每千曝光回复 '+fmt(group.per_1000.replies)+' / 主页点击 '+fmt(group.per_1000.profile_clicks)+' / 归因关注 '+fmt(group.per_1000.attributed_follows)+'，三项齐全 '+fmt(group.growth_comparable_count)+' 条','fine'));}catch{/* Old report unavailable; status remains visible. */}
      try{const ai=JSON.parse(report.ai_json);for(const [key,title] of Object.entries({observed_strengths:'AI 观察：相对较好',observed_weaknesses:'AI 观察：相对较弱',limitations:'局限与待验证解释'}))if(ai.review?.[key])section.append(node('h4',title),node('p',ai.review[key]));if(ai.proposal?.hypothesis)section.append(node('h4','下一轮待批准测试'),node('p',ai.proposal.hypothesis));}catch{/* No AI call by default. */}section.append(node('small','AI 解读属于建议，原始统计见上；相关性不证明因果。'));$('weekly-reports').append(section);}
    for(const s of data.strategies||[]){const p=record(s.proposal_json);if(!p)continue;const card=node('article',undefined,'analysis-strategy');card.append(node('h3',({proposed:'待批准建议',approved:'隔离试验已批准',revoked:'隔离试验已撤销'})[s.status]||'状态待核对'),node('p',p.hypothesis),node('p','保留探索 '+fmt(p.exploration_percent)+'% · 建议时段 '+(p.posting_hours||[]).join('、')+' 时（上海）','fine'));const mix=node('p',Object.entries(p.content_mix||{}).map(([k,v])=>(TYPES[k]||k)+' '+v+'%').join(' · '),'fine');card.append(mix);if(['proposed','approved'].includes(s.status)){const button=node('button',s.status==='proposed'?'审查并批准隔离试验':'撤销隔离试验资格','button ghost');button.onclick=()=>{state.confirmation={id:s.id,action:s.status==='proposed'?'approve':'revoke'};$('strategy-confirm-text').textContent=(s.status==='proposed'?'确认批准这个版本的7天隔离试验资格？':'确认撤销该版本的隔离试验资格？')+' 此操作仅更新试验资格，上方动态配比由运行评估单独记录。';$('strategy-confirm').classList.remove('hidden');controls();};card.append(button);}$('strategies').append(card);}
  }
  async function authenticate(){try{const s=await api('/api/session');if(!s.authenticated||!/^[a-f0-9]{64}$/.test(s.csrf_token||''))throw Error('登录校验失败');state.authenticated=true;state.csrf=s.csrf_token;$('auth-screen').classList.add('hidden');$('analytics-app').classList.remove('hidden');controls();await load();}catch(e){$('auth-message').textContent=e.message;controls();}}
  async function importCSV(apply){if(!state.csv||apply&&state.previewed!==state.csv)return;state.busy=true;controls();const raw=state.csv;try{const result=await api('/api/analytics/import',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':state.csrf},body:JSON.stringify({kind:$('import-kind').value,csv:raw,apply})});if(raw!==state.csv)return;state.previewed=apply?null:raw;$('csv-result').textContent=(apply?'已导入 ':'预检通过 ')+result.unique_rows+' 条。来源为本人导出，未通过平台接口核实。';if(apply){$('provider').value='csv';await load();}}catch(e){state.previewed=null;$('csv-result').textContent=e.message;}finally{state.busy=false;controls();}}
  $('retry').onclick=authenticate;$('refresh').onclick=load;for(const id of ['provider','window','days'])$(id).onchange=load;$('ranking-sort').onchange=rankings;$('more-posts').onclick=()=>{state.visible+=10;rankings();};
  let fileRead=0;
  $('csv-file').onchange=async()=>{const id=++fileRead;state.csv=null;state.previewed=null;controls();const f=$('csv-file').files?.[0];if(!f)return;if(f.size>1000000){$('csv-result').textContent='文件超过 1 MB。';return;}try{const text=await f.text();if(id!==fileRead||!state.authenticated)return;state.csv=text;}catch{if(id===fileRead)$('csv-result').textContent='文件读取失败，请重新选择。';}controls();};
  $('import-kind').onchange=()=>{state.previewed=null;$('csv-columns').textContent=templates[$('import-kind').value];controls();};$('import-kind').onchange();
  $('csv-template').onclick=()=>{const blob=new Blob([templates[$('import-kind').value]+'\n'],{type:'text/csv;charset=utf-8'}),url=URL.createObjectURL(blob),a=node('a');a.href=url;a.download='analytics-'+$('import-kind').value+'-template.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),0);};
  $('csv-preview').onclick=()=>importCSV(false);$('csv-apply').onclick=()=>importCSV(true);$('strategy-no').onclick=()=>{state.confirmation=null;$('strategy-confirm').classList.add('hidden');controls();};
  $('strategy-yes').onclick=async()=>{if(!state.confirmation||state.busy)return;state.busy=true;controls();const action=state.confirmation;state.confirmation=null;try{const result=await api('/api/analytics/strategy',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':state.csrf},body:JSON.stringify(action)});notice(result.notice);await load();}catch(e){notice(e.message);}finally{state.busy=false;controls();}};
  window.addEventListener('pagehide',()=>{fileRead++;state.request++;state.authenticated=false;state.csrf=null;state.csv=null;clear();controls();});
  window.addEventListener('pageshow',event=>{if(event.persisted)authenticate();});
  authenticate();
})();
