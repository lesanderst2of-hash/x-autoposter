(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const state = { authenticated: false, csrf: null, view: "overview", postStatus: "ready", overview: null, controlFresh: false, confirmedControl: null, nextRequest: 0, deploymentRequest: 0, postRequest: 0, runRequest: 0, trendRequest: 0, readEpoch: 0, loading: false, mutating: false };
  const viewNames = { overview: "首页", posts: "帖子", runs: "运行记录", trends: "热点", settings: "设置" };
  const postNames = { ready: "已审核备选", queued: "已排期", published: "已发布" };
  const categoryNames = { ai_news: "AI 资讯", hot_take: "热点观点", tool_review: "工具实践", project_intro: "项目介绍", life_discussion: "生活讨论", unknown: "分类未记录" };
  const formNames = { text: "纯文字", native_quote: "原生引用卡", image: "独立图片", video: "独立视频 / 动图", unknown: "形式未记录" };
  const runNames = { complete: "已完成", completed: "已完成", preflight_complete: "预检完成", running: "运行中", starting: "启动中", paused: "已暂停", failed: "失败", deferred: "暂缓执行", capacity_or_budget_limited: "容量或请求限制", x_trends_complete: "热点采样完成", x_trends_failed: "热点采样失败", x_agent_reach_complete: "X 讨论采集完成", x_agent_reach_failed: "X 讨论采集未完成", duplicate_task_skipped: "同轮任务已处理" };
  const generationStages = { collect: "采集", rank: "选题", compose: "写作", draft_check: "本地草稿检查", audit: "独立审核", persist: "保存审核结果" };
  const generationOutcomes = { not_attempted: "本轮未尝试生成", generation_in_progress: "生成进行中", no_generation_capacity: "没有生成容量",
    no_fresh_candidates: "没有合格新素材", no_eligible_topics: "没有通过选题门槛的主题", no_drafts_returned: "写作未返回草稿",
    draft_checks_rejected: "草稿未通过本地检查", audit_rejected: "草稿未通过独立审核", post_not_saved: "审核通过但未保存新稿",
    generated: "已生成审核合格稿", ai_budget_limited: "生成受预算或冷却限制", model_output_deferred: "模型响应无效，保留检查点",
    generation_deferred: "生成暂缓，保留检查点", configuration_or_credentials_rejected: "配置或凭据被拒绝",
    project_snapshot_invalidated: "项目资料已变化或失效", x_snapshot_invalidated: "X 来源证据已变化或失效" };
  const draftRejectionNames = { sensitive_content: "敏感内容", political_topic_excluded: "题材排除", unverified_trend_claim: "缺少热度证据",
    links_mentions_or_empty: "正文为空或含不允许的链接提及", no_evidence_claims: "缺少事实证据", invalid_source_or_quote: "来源或摘录不匹配",
    unsupported_number: "数字缺少来源", too_many_sources_for_short_post: "短帖来源数量超限", overlength: "超过发布字数限制",
    text_duplicate: "正文重复", verbatim_source: "摘录条件不满足", previously_covered_source: "来源已覆盖", content_type_mismatch: "内容类别不一致",
    native_quote_required: "引用形式不符合要求", unsupported_firsthand_experience: "缺少亲测记录", invalid_or_duplicate_key: "草稿标识无效或重复", other: "其他本地检查" };
  const auditRejectionNames = { missing_or_duplicate_review: "审核结果缺失或重复", unsupported_facts: "事实证据不足", unsafe: "安全审核未通过",
    duplicate: "重复事件", not_original: "归因或原创完整性未通过", not_relevant: "读者相关性不足", style_generic_stance_tail: "风格：空泛态度尾句",
    style_repeated_generic_frame: "风格：重复泛评框架", invalid_style_review: "风格审核结果无效", quality_below_threshold: "质量未达到现有门槛", other: "其他审核检查" };
  const secretParams = new Set(["api_key", "apikey", "key", "access_token", "token", "password", "secret", "signature"]);

  class APIError extends Error {
    constructor(status, loginUrl = "/", code = null) {
      super("Cloud console request failed"); this.status = status; this.loginUrl = loginUrl;
      this.code = ["worker_active", "unresolved_posts"].includes(code) ? code : null;
    }
  }
  const text = (value, maximum = 50000) => typeof value === "string" ? value.slice(0, maximum) : "";
  function node(tag, content, className) {
    const element = document.createElement(tag);
    if (content !== undefined) element.textContent = content;
    if (className) element.className = className;
    return element;
  }
  function number(value) {
    if (typeof value === "string" && /^\d+(?:\.\d+)?$/.test(value)) value = Number(value);
    return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= Number.MAX_SAFE_INTEGER ? value : null;
  }
  function count(value) { const n = number(value); return n !== null && Number.isInteger(n) ? n : null; }
  function money(value) { const n = number(value); return n === null ? "—" : "$" + n.toFixed(6).replace(/0+$/, "").replace(/\.$/, ""); }
  function date(value) {
    if (typeof value !== "string" || !/[T ]\d{2}:\d{2}.*(?:Z|[+-]\d{2}:\d{2})$/.test(value)) return "时间未确认";
    const parsed = new Date(value);
    if (!Number.isFinite(parsed.getTime())) return "时间未确认";
    let timezone = state.overview?.timezone || "Asia/Shanghai";
    try { return new Intl.DateTimeFormat("zh-CN", { timeZone: timezone, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).format(parsed); }
    catch { timezone = "Asia/Shanghai"; return new Intl.DateTimeFormat("zh-CN", { timeZone: timezone, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(parsed); }
  }
  function safeSource(raw) {
    if (typeof raw !== "string" || raw.length > 4096 || /[\x00-\x20\x7f\\]/.test(raw)) return null;
    try {
      const value = new URL(raw);
      if (value.protocol !== "https:" || value.username || value.password || value.port && value.port !== "443") return null;
      const host = value.hostname.toLowerCase();
      if (!host.includes(".") || host === "localhost" || host.endsWith(".localhost") || host.endsWith(".local") || host.startsWith("0.") || host.startsWith("127.") || host.startsWith("10.") || host.startsWith("192.168.") || host.startsWith("169.254.") || /^172\.(?:1[6-9]|2\d|3[01])\./.test(host)) return null;
      for (const key of value.searchParams.keys()) if (secretParams.has(key.toLowerCase())) return null;
      return value;
    } catch { return null; }
  }
  function safeLogin(raw) {
    try {
      if (typeof raw !== "string" || raw.length > 4096 || /[\x00-\x20\x7f\\]/.test(raw)) return "/";
      const value = new URL(raw, window.location.origin);
      if (value.origin !== window.location.origin || value.username || value.password) return "/";
      return value.pathname + value.search;
    } catch { return "/"; }
  }
  function notice(message, warning = false) {
    $("notice").textContent = message;
    $("notice").classList.remove("hidden");
    $("notice").classList.toggle("warning", warning);
  }
  function connection(message, kind = "ok", detail = "") {
    $("connection-state").textContent = message; $("connection-state").dataset.state = kind;
    $("connection-detail").textContent = detail;
  }
  function clearProtected() {
    for (const id of ["posts", "runs", "trends", "schedule"]) $(id).replaceChildren();
    for (const id of ["ready-count", "count-ready", "count-queued", "count-published", "count-uncertain", "cost-day", "cost-month", "usage-calls"]) $(id).textContent = "—";
    $("identity").textContent = "";
    $("identity").classList.add("hidden");
    $("control-title").textContent = "尚未核验云端状态";
    $("control-detail").textContent = "";
    $("observed-at").textContent = "尚未读取云端状态";
    $("posts-summary").textContent = "";
    $("post-filters").replaceChildren();
    $("usage-note").textContent = "";
    $("trend-title").textContent = "等待采样状态";
    $("trend-info").textContent = "";
    $("schedule-heading").textContent = "每日发布计划";
    $("notice").textContent = "";
    $("notice").classList.add("hidden");
    state.nextRequest += 1;
    state.deploymentRequest += 1; state.postRequest += 1; state.runRequest += 1; state.trendRequest += 1;
    $("deployment-summary").textContent = "等待读取部署状态。";
    $("deployment-details").replaceChildren();
    clearNext("等待读取实际排期。");
    $("attention").textContent = ""; $("attention").classList.add("hidden");
  }
  function deny(status, loginUrl = "/") {
    state.authenticated = false; state.csrf = null; state.overview = null; state.controlFresh = false; state.confirmedControl = null;
    clearProtected(); connection("登录待核验", "warning", "重新登录后再读取云端记录"); updateButtons();
    $("production-app").classList.add("hidden");
    $("auth-screen").classList.remove("hidden");
    $("auth-heading").textContent = status === 403 ? "请求未获授权" : "登录后查看云端状态";
    $("auth-message").textContent = status === 403 ? "当前账号或会话未通过权限校验。请确认 Cloudflare Access 仅允许你自己的账号访问；不会自动重试操作。" : "请通过 Cloudflare Access 登录。真实正文和生产记录已从页面清除。";
    $("login-link").href = safeLogin(loginUrl);
    $("login-link").classList.remove("hidden");
    $("auth-retry").classList.remove("hidden");
  }
  function handle(error, fallback = "云端数据暂时不可用，请刷新后重试。") {
    if (error instanceof APIError && [401, 403].includes(error.status)) deny(error.status, error.loginUrl);
    else { connection("部分数据未读到", "warning", "请刷新核对；缺失数据不按零显示"); notice(fallback, true); }
  }
  function updateButtons() {
    const busy = state.loading || state.mutating;
    $("refresh").disabled = !state.authenticated || busy;
    const paused = state.overview?.control?.paused;
    $("pause").disabled = !state.authenticated || busy || !state.controlFresh || paused !== false;
    $("resume").disabled = !state.authenticated || busy || !state.controlFresh || paused !== true;
    $("pause").classList.toggle("hidden", !state.authenticated || !state.controlFresh || paused !== false);
    $("resume").classList.toggle("hidden", !state.authenticated || !state.controlFresh || paused !== true);
  }
  async function request(path, options = {}, expectedStatus = null) {
    const controller = new AbortController(); let timer;
    const operation = (async () => {
      // Keep the deadline through JSON decoding, and preserve the Origin on writes.
      const response = await fetch(path, { credentials: "same-origin", mode: "cors", redirect: "manual", cache: "no-store", signal: controller.signal, ...options, headers: { Accept: "application/json", ...(options.headers || {}) } });
      if (response.type === "opaqueredirect" || response.status === 0) throw new APIError(401);
      const contentType = response.headers?.get("content-type");
      if (contentType && !/application\/json/i.test(contentType)) throw new APIError(401);
      let result;
      try { result = await response.json(); } catch { throw new APIError(response.status || 500); }
      if (!response.ok) throw new APIError(response.status, result?.login_url, result?.code);
      if (expectedStatus !== null && response.status !== expectedStatus) throw new APIError(500);
      if (!result || typeof result !== "object" || Array.isArray(result)) throw new APIError(500);
      return result;
    })();
    const deadline = new Promise((resolve, reject) => { timer = setTimeout(() => { reject(new APIError(408)); controller.abort(); }, 30000); });
    try { return await Promise.race([operation, deadline]); } finally { clearTimeout(timer); }
  }

  async function session() {
    const epoch = state.readEpoch;
    const result = await request("/api/session");
    if (result.authenticated !== true || !result.identity || typeof result.identity.email !== "string" || !result.identity.email.includes("@") || typeof result.csrf_token !== "string" || !result.csrf_token || result.csrf_token.length > 4096 || /[\x00-\x20\x7f]/.test(result.csrf_token)) throw new APIError(401);
    if (epoch !== state.readEpoch) throw new APIError(409);
    state.authenticated = true; state.csrf = result.csrf_token;
    $("identity").textContent = text(result.identity.email, 320);
    $("identity").classList.remove("hidden");
    $("auth-screen").classList.add("hidden");
    $("production-app").classList.remove("hidden");
  }
  function renderControl(control) {
    if (!control || typeof control.paused !== "boolean") {
      $("control-title").textContent = "状态未确认";
      $("control-detail").textContent = "点刷新核验后，再操作。";
      updateButtons(); return;
    }
    $("control-title").textContent = control.paused ? "已暂停安排新帖" : "允许安排新帖";
    $("control-detail").textContent = control.paused ? "程序不再新增排期。" : "程序可以新增排期。";
    if (control.updated_at) $("control-detail").textContent += " 更新于 " + date(control.updated_at) + "。";
    updateButtons();
  }
  function controlAcknowledgment(result, action) {
    const exact = (value, keys) => value && typeof value === "object" && !Array.isArray(value)
      && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
    const control = result?.control;
    const time = typeof control?.updated_at === "string" ? control.updated_at : "";
    const validTime = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(time)
      && Number.isFinite(Date.parse(time)) && new Date(time).toISOString().slice(0, 19) === time.slice(0, 19);
    if (!exact(result, ["control", "notice"]) || !exact(control, ["paused", "reason", "updated_at"])
        || control.paused !== (action === "pause") || typeof control.reason !== "string" || control.reason.length > 2000
        || typeof result.notice !== "string" || result.notice.length > 1000 || !validTime) throw new APIError(500);
    return { paused: control.paused, reason: control.reason, updated_at: time };
  }
  function confirmedRefreshMessage(action) {
    return "本次" + (action === "pause" ? "暂停" : "恢复") + "已确认；当前状态刷新失败，请手动刷新。核验最新状态前不会再次提交操作。";
  }
  function renderConfirmedControl(confirmation) {
    const label = confirmation.action === "pause" ? "暂停" : "恢复";
    $("control-title").textContent = "本次" + label + "已确认";
    $("control-detail").textContent = "最新开关状态待刷新。确认于 " + date(confirmation.control.updated_at) + "。";
    updateButtons();
  }
  function renderSchedule(schedule) {
    const holder = $("schedule"); holder.replaceChildren(); holder.className = "";
    $("schedule-heading").textContent = "每日发布计划";
    const days = schedule?.days;
    if (!Array.isArray(days) || !days.length || days.length > 2 || days.some(day => !day || !/^\d{4}-\d{2}-\d{2}$/.test(day.date) || !Array.isArray(day.slots) || day.slots.length > 20 || day.slots.some(slot => !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(slot)))) {
      holder.append(node("p", "云端尚未提供与生产程序一致的计划。请在 GitHub 查看运营配置；这里不生成近似时间表。", "fine")); return;
    }
    const mode = schedule.mode;
    $("schedule-heading").textContent = mode === "random_daily" ? "每日随机计划" : mode === "fixed" ? "每日固定计划" : "每日发布计划";
    $("schedule-timezone").textContent = schedule.timezone === "Asia/Shanghai" || state.overview?.timezone === "Asia/Shanghai" ? "上海时间" : text(schedule.timezone || state.overview?.timezone || "时区未确认", 100);
    const quietWindows = days.map(day => {
      const quiet = day.quiet_window;
      return mode === "random_daily" && quiet?.duration_minutes === 300
        && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(quiet.start)
        && /^(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)$/.test(quiet.end) ? quiet : null;
    });
    days.forEach((day, index) => {
      const section = node("section", undefined, "schedule-day");
      section.append(node("p", (index === 0 ? "今天 · " : "明天 · ") + day.date, "schedule-date"));
      const quiet = quietWindows[index];
      if (quiet) {
        section.append(node("p", "不发帖时段：" + quiet.start + "–" + quiet.end + " · 连续 5 小时", "fine"));
      }
      const slots = node("div", undefined, "slots");
      if (!day.slots.length) slots.append(node("span", "当天未提供计划时间。", "fine"));
      for (const slot of day.slots) slots.append(node("span", slot, "slot"));
      section.append(slots); holder.append(section);
    });
    const target = count(schedule.daily_target);
    const timing = mode === "random_daily" ? "每天重新生成随机时间" + (quietWindows.every(Boolean) ? "，并预留连续 5 小时不发帖" : "") : mode === "fixed" ? "按配置的固定时间执行" : "按云端提供的时间执行";
    holder.append(node("p", (target === null ? "按云端运营配置安排时间；" : "每日目标 " + target + " 条；") + timing + "，生产记录显示实际排期。", "schedule-caption"));
  }
  function renderOverview(result) {
    state.overview = result;
    state.controlFresh = typeof result.control?.paused === "boolean";
    if (state.controlFresh) state.confirmedControl = null;
    renderControl(result.control);
    const counts = result.counts || {};
    $("ready-count").textContent = count(counts.ready) ?? "—";
    $("count-ready").textContent = count(counts.ready) ?? "—";
    $("count-queued").textContent = count(counts.queued) ?? "—";
    $("count-published").textContent = count(counts.published) ?? "—";
    const uncertain = count(counts.uncertain), sending = count(counts.sending);
    $("count-uncertain").textContent = uncertain !== null && sending !== null ? uncertain + sending : "—";
    const attention = uncertain !== null && sending !== null ? uncertain + sending : null;
    $("attention").classList.toggle("hidden", attention === null || attention === 0);
    $("attention").textContent = attention ? "有 " + attention + " 条提交需核对。请先查看帖子和运行记录。" : "";
    const day = result.usage?.day || {}, month = result.usage?.month || {};
    $("cost-day").textContent = money(day.effective_usd);
    $("cost-month").textContent = money(month.effective_usd);
    $("usage-calls").textContent = (count(day.calls) ?? "—") + " / " + (count(month.calls) ?? "—");
    const pending = count(month.unconfirmed);
    $("usage-note").textContent = pending === null ? "未提供费用确认状态，请结合服务商账单核对。" : pending ? "本月有 " + pending + " 笔未确认请求，相关金额包含费用预留上界。" : "本月账本中没有未确认请求。";
    $("observed-at").textContent = result.observed_at ? "读取于 " + date(result.observed_at) + " · 生产数据库" : "云端未提供读取时间";
    renderSchedule(result.schedule);
  }
  async function loadOverview() {
    const epoch = state.readEpoch;
    const result = await request("/api/overview");
    if (epoch !== state.readEpoch) throw new APIError(409);
    if (state.authenticated) renderOverview(result);
  }
  function shortPreview(body) {
    const characters = Array.from(body.replace(/\s+/g, " ").trim());
    return characters.slice(0, 140).join("") + (characters.length > 140 ? "…" : "");
  }
  function clearNext(message, heading = "—") {
    $("next-time").textContent = heading;
    $("next-heading").textContent = "下一条已排期";
    $("next-status").textContent = message;
    $("next-preview").textContent = "";
    $("next-date").textContent = "";
    for (const id of ["next-fulltext", "next-links", "next-copy"]) $(id).replaceChildren();
    $("next-details").classList.add("hidden"); $("next-details").open = false;
  }
  function queuedTime(value) {
    if (typeof value !== "string") return null;
    const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?(Z|[+-](\d{2}):(\d{2}))$/.exec(value);
    if (!match) return null;
    const year = Number(match[1]), month = Number(match[2]), day = Number(match[3]);
    if (year < 1970 || month < 1 || month > 12 || day < 1 || day > new Date(Date.UTC(year, month, 0)).getUTCDate()
        || Number(match[4]) > 23 || Number(match[5]) > 59 || Number(match[6]) > 59
        || match[7] !== "Z" && (Number(match[8]) > 23 || Number(match[9]) > 59)) return null;
    const timestamp = Date.parse(value);
    return Number.isFinite(timestamp) ? timestamp : null;
  }
  function shanghaiParts(value) {
    return Object.fromEntries(new Intl.DateTimeFormat("en", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
      .formatToParts(new Date(value)).filter(part => part.type !== "literal").map(part => [part.type, part.value]));
  }
  function nextTime(value) {
    const parts = shanghaiParts(value), today = shanghaiParts(Date.now());
    const key = p => p.year + "-" + p.month + "-" + p.day;
    const tomorrow = new Date(Date.UTC(Number(today.year), Number(today.month) - 1, Number(today.day) + 1)).toISOString().slice(0, 10);
    const day = key(parts) === key(today) ? "今天" : key(parts) === tomorrow ? "明天" : parts.month + "/" + parts.day;
    return day + " " + parts.hour + ":" + parts.minute;
  }
  function fullDate(value) {
    if (queuedTime(value) === null) return "时间未确认";
    return new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" }).format(new Date(value));
  }
  async function loadNextQueued() {
    const requestId = ++state.nextRequest;
    clearNext("正在读取实际排期…");
    try {
      const result = await request("/api/posts?status=queued");
      if (!state.authenticated || requestId !== state.nextRequest) return;
      if (result.status !== "queued" || !Array.isArray(result.posts)) throw new APIError(500);
      const now = Date.now(), future = []; let overdue = 0, incomplete = 0;
      for (const post of result.posts.slice(0, 100)) {
        if (!post || typeof post.status !== "string") { incomplete += 1; continue; }
        if (post.status !== "queued") continue;
        if (typeof post.text !== "string" || !post.text.length || post.text.length > 50000) { incomplete += 1; continue; }
        const due = queuedTime(post.due_at);
        if (due === null) incomplete += 1;
        else if (due <= now) overdue += 1;
        else future.push({ post, due });
      }
      future.sort((a, b) => a.due - b.due);
      const next = future[0]?.post;
      if (!next) {
        if (incomplete) clearNext("排期记录的时间或内容未确认，请刷新后核对。", "未确认");
        else if (overdue) clearNext("已读到的排期时间已过，等待发布对账；暂未读到未来排期。", "待核验");
        else clearNext("本次没有读到未来已排期帖子。", "暂无未来排期");
        return;
      }
      $("next-heading").textContent = incomplete ? "已知未来排期" : "下一条已排期";
      $("next-time").textContent = nextTime(next.due_at);
      $("next-status").textContent = "上海时间 · 实际排期记录。" + (incomplete ? "另有 " + incomplete + " 条时间或内容不完整，暂不能确认全部排期先后。" : "")
        + (overdue ? "另有 " + overdue + " 条已过排期，待发布对账。" : "");
      $("next-date").textContent = "计划时间：" + fullDate(next.due_at) + "（上海时间）";
      $("next-preview").textContent = shortPreview(next.text);
      $("next-fulltext").textContent = next.text;
      $("next-links").append(sourceLinks(next.text)); $("next-copy").append(copyButton(next.text));
      $("next-details").classList.remove("hidden");
    } catch (error) {
      if (!state.authenticated || requestId !== state.nextRequest) return;
      clearNext("排期暂时无法读取，请手动刷新。", "未确认");
      handle(error, "排期暂时无法读取，请手动刷新。");
    }
  }
  function empty(holder, heading, message) {
    holder.replaceChildren();
    const card = node("article", undefined, "panel empty");
    card.append(node("h3", heading), node("p", message)); holder.append(card);
  }
  function sourceLinks(body, direct) {
    const urls = [...(body.match(/https:\/\/[^\s<>"'\x00-\x1f]+/g) || []), ...(direct ? [direct] : [])];
    const seen = new Set(), holder = node("div", undefined, "source-links");
    for (let raw of urls.slice(0, 20)) {
      raw = raw.replace(/[，。；、）)\]}]+$/, "");
      const url = safeSource(raw);
      if (!url || seen.has(url.href)) continue;
      seen.add(url.href);
      const link = node("a", "查看原始来源 · " + url.hostname);
      link.href = url.href; link.target = "_blank"; link.rel = "noopener noreferrer";
      holder.append(link);
    }
    return holder;
  }
  function sourceMedia(post) {
    const items = [], seen = new Set(), labels = { image: "图片", video: "视频", gif: "动图" };
    for (const item of (Array.isArray(post.media) ? post.media.slice(0, 16) : [])) {
      if (!item || !Object.hasOwn(labels, item.type)) continue;
      const url = safeSource(item.url), source = safeSource(item.source_url);
      if (!url || !source || seen.has(url.href)) continue;
      seen.add(url.href); items.push({ type: item.type, url, source });
      if (items.length === 4) break;
    }
    const presentation = post.presentation, quote = presentation?.intent === "native_quote";
    const delivery = presentation ? presentation.delivery : post.status !== "ready" ? post.media_delivery?.status : "unknown";
    const fallback = !quote && delivery === "text_fallback";
    if (!items.length && !fallback && !presentation?.selection_reason && !quote) return null;
    const block = node("section", undefined, "post-media"), heading = node("div", undefined, "media-heading");
    const counts = Object.entries(labels).map(([type, label]) => {
      const count = items.filter(item => item.type === type).length;
      return count ? label + " × " + count : null;
    }).filter(Boolean);
    heading.append(node("strong", quote ? "引用原帖中的素材" : (["image", "video"].includes(presentation?.intent) ? "独立附件" : "素材记录") + (counts.length ? " · " + counts.join("、") : "")));
    if (fallback) heading.append(node("span", "仅正文与来源链接", "media-state fallback"));
    else if (quote) heading.append(node("span", "引用卡不计作独立附图", "media-state"));
    else if (post.status !== "ready" && delivery === "attached") heading.append(node("span", "Buffer 已受理附件", "media-state"));
    else if (!items.length && presentation?.intent === "text" && post.status === "ready") heading.append(node("span", "未附图 · 仅文字", "media-state"));
    else heading.append(node("span", post.status === "ready" ? "待附加" : "素材状态未确认", "media-state"));
    block.append(heading);
    const links = node("div", undefined, "media-links"), sources = new Map();
    items.forEach((item, index) => {
      const link = node("a", "打开" + labels[item.type] + "素材 " + (index + 1) + " ↗");
      link.href = item.url.href; link.target = "_blank"; link.rel = "noopener noreferrer";
      links.append(link); sources.set(item.source.href, item.source);
    });
    for (const source of sources.values()) {
      const link = node("a", "素材来源 · " + source.hostname);
      link.href = source.href; link.target = "_blank"; link.rel = "noopener noreferrer";
      links.append(link);
    }
    if (links.childNodes.length) block.append(links);
    if (fallback) block.append(node("p", "素材未能附上，这条保留正文和来源链接。", "media-note"));
    if (items.length) block.append(node("p", "点击才加载外部素材；预览不代表 X 实际显示。", "media-note"));
    const reasons = { authorized_attachment: "已按登记的自有或授权范围选定附件，提交前还会复核。",
      native_quote_preferred: "本条采用引用卡，保留原作者和原帖媒体。",
      missing_authorization: "缺少适用的转载授权，不能独立附图。",
      missing_hosted_asset: "尚无可供 Buffer 读取的公开素材地址。",
      media_disabled: "当前独立附件功能未开启。",
      no_media: "这条没有可用媒体素材。",
      media_constraints: "素材未通过格式、数量或大小检查。",
      permission_expired: "素材授权已过期，需更新登记。" };
    const rights = { owned: "本人自有", permission: "已取得授权", mixed: "自有与已授权", unknown: "授权信息未记录" };
    if (!quote && items.length) block.append(node("p", "登记依据：" + (rights[presentation?.rights_status] || rights.unknown), "media-note"));
    const reason = reasons[presentation?.selection_reason];
    if (reason && !["authorized_attachment", "native_quote_preferred"].includes(presentation.selection_reason))
      block.append(node("p", reason, "media-note"));
    if (items.length || quote) {
      const detail = node("details", undefined, "media-help");
      detail.append(node("summary", "素材核验说明"));
      if (reason) detail.append(node("p", reason, "media-note"));
      if (!quote) detail.append(node("p", "登记不等于当前授权仍然有效。提交前须再次检查来源、素材地址、授权期限和格式。", "media-note"));
      if (!quote && post.status !== "ready" && delivery === "attached") detail.append(node("p", "仅表示发布接口受理过附件；X 实际显示需打开已发布原帖核对。", "media-note"));
      block.append(detail);
    }
    return block;
  }
  function postClassification(post) {
    const presentation = post.presentation || {}, block = node("div", undefined, "post-classification");
    const category = Object.hasOwn(categoryNames, presentation.content_type) ? presentation.content_type : "unknown";
    const form = Object.hasOwn(formNames, presentation.intent) ? presentation.intent : "unknown";
    block.append(node("span", "内容 · " + categoryNames[category], "content-badge"),
      node("span", (post.status === "ready" ? "拟用形式 · " : "形式记录 · ") + formNames[form], "form-badge"));
    if (presentation.delivery === "text_fallback") block.append(node("span", "提交时已回退纯文字", "warning-badge"));
    if (post.status !== "ready" && presentation.delivery === "unknown") block.append(node("span", "媒体结果未记录", "muted-badge"));
    return block;
  }
  function projectDetails(post) {
    const project = post.presentation?.project;
    if (post.presentation?.content_type !== "project_intro" && project?.status !== "documented") return null;
    const block = node("details", undefined, "project-detail");
    block.append(node("summary", project?.status === "documented" ? "项目资料 · 已登记原文" : "项目资料 · 未记录资料包"));
    if (project?.status !== "documented" || !Array.isArray(project.sources) || !project.sources.length) {
      block.append(node("p", "这条记录没有项目资料包，不能据此判断功能、适用场景或限制已补齐。旧帖不会自动重新分类。", "fine"));
      return block;
    }
    const releases = { shipped: "已提供", preview: "预览 / 候补", roadmap: "路线图计划" };
    const relations = { none_declared: "未声明合作", owned_project: "自有项目", sponsored: "赞助合作", affiliate: "推广分成" };
    for (const source of project.sources.slice(0, 4)) {
      const url = safeSource(source.url);
      if (!url) continue;
      const section = node("section", undefined, "project-source");
      const link = node("a", text(source.name, 200) || "项目原始资料");
      link.href = url.href; link.target = "_blank"; link.rel = "noopener noreferrer";
      section.append(link, node("p", (releases[source.release_status] || "阶段未知") + " · " + (relations[source.relationship] || "合作关系未知"), "fine"));
      section.append(node("p", source.observed_at ? "原文记录于 " + date(source.observed_at) : "原文记录时间未确认", "fine"));
      if (source.capability_quote) section.append(node("p", "用途原文：“" + text(source.capability_quote, 801) + "”", "project-excerpt"));
      if (source.limitation_quote) section.append(node("p", "限制原文：“" + text(source.limitation_quote, 801) + "”", "project-excerpt"));
      if (!source.capability_quote || !source.limitation_quote) section.append(node("p", "用途或限制摘录未完整读回；请打开原始资料核对。", "fine"));
      block.append(section);
    }
    block.append(node("p", "资料由运营者登记并复核来源；不代表本账号亲自使用，也不代表控制台刚完成联网核验。生成和提交仍需通过时效与独立审核。", "fine"));
    return block;
  }
  function renderPostFilters(posts, render) {
    const holder = $("post-filters"); holder.replaceChildren();
    const category = node("select"), form = node("select");
    category.id = "post-category-filter"; category.setAttribute("aria-label", "按内容类型筛选");
    form.id = "post-form-filter"; form.setAttribute("aria-label", "按记录的发布形式筛选");
    for (const [value, label] of [["all", "全部内容"], ...Object.entries(categoryNames)]) {
      const option = node("option", label); option.value = value; if (value === "all") option.selected = true; category.append(option);
    }
    for (const [value, label] of [["all", "全部形式"], ...Object.entries(formNames)]) {
      const option = node("option", label); option.value = value; if (value === "all") option.selected = true; form.append(option);
    }
    const categoryLabel = node("label", "内容类型"), formLabel = node("label", "发布形式");
    categoryLabel.append(category); formLabel.append(form); holder.append(categoryLabel, formLabel);
    const apply = () => {
      const filtered = posts.filter(post => (category.value === "all" || (post.presentation?.content_type || "unknown") === category.value)
        && (form.value === "all" || (post.presentation?.intent || "unknown") === form.value));
      render(filtered); $("posts-summary").textContent = "本次读取 " + posts.length + " 条" + postNames[state.postStatus] + "，筛选显示 " + filtered.length + " 条。类型与形式分别统计；引用卡不计作独立附图。";
    };
    category.addEventListener("change", apply); form.addEventListener("change", apply);
  }
  function copyButton(body) {
    const button = node("button", "复制全文", "button ghost small");
    button.addEventListener("click", async () => {
      try {
        if (!state.authenticated || !navigator.clipboard?.writeText) throw new Error("Clipboard unavailable");
        await navigator.clipboard.writeText(body); button.textContent = "已复制";
      } catch { button.textContent = "复制不可用，请手动选择正文"; }
    });
    return button;
  }
  async function loadPosts() {
    const status = state.postStatus, requestId = ++state.postRequest;
    $("post-filters").replaceChildren();
    empty($("posts"), "正在读取内容", "只展示选定状态的生产记录。");
    $("posts-summary").textContent = "正在读取" + postNames[status] + "…";
    try {
      const result = await request("/api/posts?status=" + status);
      if (!state.authenticated || status !== state.postStatus || requestId !== state.postRequest) return;
      if (!Array.isArray(result.posts)) throw new APIError(500);
      const posts = result.posts.slice(0, 100).filter(post => post && post.status === status && typeof post.text === "string" && post.text.length > 0 && post.text.length <= 50000);
      $("posts-summary").textContent = "本次读取 " + posts.length + " 条" + postNames[status] + "记录。";
      if (!posts.length) { empty($("posts"), "暂无" + postNames[status], status === "ready" ? "有素材通过生产程序的独立审核后，才会出现在这里。" : "生产数据库中尚无可显示的这类记录。"); return; }
      const render = shown => {
      $("posts").replaceChildren();
      if (!shown.length) { empty($("posts"), "没有匹配的帖子", "试试其他内容类型或发布形式；这里仅筛选本次读取的记录。"); return; }
      for (const post of shown) {
        const card = node("article", undefined, "panel post-card");
        const meta = node("div", undefined, "post-meta");
        const score = number(post.quality_score);
        meta.append(node("span", postNames[status]), node("span", score === null ? "审核评分未提供" : "独立审核 " + score + " 分"));
        card.append(meta, postClassification(post), node("h3", text(post.topic, 4000) || "正文记录"), node("p", shortPreview(post.text), "post-preview"));
        const full = node("details", undefined, "post-full");
        full.append(node("summary", "阅读全文"), node("div", post.text, "post-body"), sourceLinks(post.text));
        card.append(full);
        const media = sourceMedia(post); if (media) card.append(media);
        const project = projectDetails(post); if (project) card.append(project);
        const dates = node("div", undefined, "post-dates");
        if (post.generated_at) dates.append(node("div", "生成：" + fullDate(post.generated_at)));
        if (post.due_at) dates.append(node("div", "计划发送：" + fullDate(post.due_at)));
        if (post.published_at) dates.append(node("div", "发布对账：" + fullDate(post.published_at)));
        if (status === "ready" && post.expires_at) dates.append(node("div", "素材有效至：" + fullDate(post.expires_at)));
        full.append(dates);
        const foot = node("div", undefined, "panel-foot");
        foot.append(node("span", status === "ready" ? "已审核 · 尚未提交" : status === "queued" ? "已排期 · 由 Buffer 执行" : "已发布 · 生产对账记录"), copyButton(post.text));
        card.append(foot); $("posts").append(card);
      }
      };
      render(posts); renderPostFilters(posts, render);
    } catch (error) { if (requestId !== state.postRequest) return; if (state.authenticated) empty($("posts"), "内容暂时不可读取", "请刷新状态后再查看。"); handle(error); }
  }
  function generationDiagnostics(stats) {
    if (!stats || typeof stats !== "object" || Array.isArray(stats)) return null;
    const bounded = value => typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value <= 1000000 ? value : null;
    const known = (labels, key) => typeof key === "string" && Object.hasOwn(labels, key) ? labels[key] : null;
    const writer = known({ "zh-evidence-led-variety-5": "v5", "zh-evidence-led-variety-6": "v6" }, stats.writing_version);
    const stage = known(generationStages, stats.generation_stage), outcome = known(generationOutcomes, stats.editorial_outcome);
    const counters = [["drafts_returned", "返回草稿"], ["drafts_accepted", "送审草稿"], ["reviews_returned", "审核返回"], ["audit_approved", "审核通过"]];
    const reasons = (raw, labels) => raw && typeof raw === "object" && !Array.isArray(raw)
      ? Object.entries(labels).filter(([key]) => bounded(raw[key]) !== null).map(([key, label]) => label + " " + raw[key]) : [];
    const draft = reasons(stats.draft_rejection_reasons, draftRejectionNames), audit = reasons(stats.audit_rejection_reasons, auditRejectionNames);
    const structure = stats.writing_structure && [1, 2].includes(stats.writing_structure.version) ? stats.writing_structure : null;
    if (!writer && !stage && !outcome && !structure && !draft.length && !audit.length && stats.ai_budget_limited !== true
        && !counters.some(([key]) => bounded(stats[key]) !== null)) return null;
    const detail = node("details", undefined, "generation-diagnostics");
    detail.append(node("summary", "生成与文风检查"));
    detail.append(node("p", "本轮生成规则：" + (writer || "未记录") + " · 进行阶段：" + (stage || "未记录"), "fine"));
    detail.append(node("p", "本轮结果：" + (outcome || "未记录") + (stats.ai_budget_limited === true && stats.editorial_outcome !== "ai_budget_limited" ? " · 生成受预算或冷却限制" : ""), "fine"));
    detail.append(node("p", counters.map(([key, label]) => label + " " + (bounded(stats[key]) ?? "未知")).join(" · "), "fine"));
    const resume = known({ collected: "已采集素材", selected: "已选主题", drafted: "已保存草稿" }, stats.resumed_content_stage);
    if (resume) detail.append(node("p", "本轮从" + resume + "恢复。", "fine"));
    if (draft.length) detail.append(node("p", "本地拒稿：" + draft.join("；"), "fine"));
    if (audit.length) detail.append(node("p", "独立审核拒稿：" + audit.join("；"), "fine"));
    if (structure) {
      detail.append(node("p", "近期结构统计 v" + structure.version + "：" + [["sample_count", "样本"], ["report_then_stance_count", "介绍后态度线索"],
        ["detail_cued_stance_count", "含细节线索"], ["explicit_news_then_view_count", "旧式显式组合"]]
        .map(([key, label]) => label + " " + (bounded(structure[key]) ?? "未知")).join(" · "), "fine"));
      const paragraphs = structure.paragraph_counts;
      if (paragraphs && typeof paragraphs === "object" && !Array.isArray(paragraphs)) {
        const counts = Array.from({ length: 101 }, (_, index) => index).filter(index => bounded(paragraphs[index]) !== null)
          .map(index => index + "段 " + paragraphs[index]);
        if (counts.length) detail.append(node("p", "段落分布：" + counts.join(" · "), "fine"));
      }
      detail.append(node("p", "结构线索不等于风格缺陷；合理两段和有依据的判断可以保留。", "fine"));
    }
    detail.append(node("p", "生成规则只标记本轮，不表示已有备选或排期已被改写。缺失计数显示未知。", "fine"));
    return detail;
  }
  async function loadRuns() {
    const requestId = ++state.runRequest;
    empty($("runs"), "正在读取任务", "读取最近的生产运行记录。");
    try {
      const result = await request("/api/runs");
      if (!state.authenticated || requestId !== state.runRequest) return;
      if (!Array.isArray(result.runs)) throw new APIError(500);
      if (!result.runs.length) { empty($("runs"), "暂无运行记录", "任务启动并保存生产结果后，会出现在这里。"); return; }
      $("runs").replaceChildren();
      for (const run of result.runs.slice(0, 100)) {
        if (!run || typeof run.status !== "string") continue;
        const row = node("article", undefined, "panel run-row");
        row.append(node("div", runNames[run.status] || text(run.status, 100), "run-status"));
        const times = node("div", undefined, "run-times");
        times.append(node("div", "开始：" + date(run.started_at)), node("div", run.finished_at ? "结束：" + date(run.finished_at) : "尚未记录结束时间"));
        const labels = { collected: "采集", fresh_candidates: "候选", selected_topics: "入选", generated: "生成", submitted: "提交", queue_size: "排队", available_slots: "可用时段", editorial_source_rejections: "素材拒绝", x_trend_candidates: "热点候选", x_sample_count: "公开样本", x_requests_attempted: "读取尝试", x_requests_completed: "读取完成" };
        const stats = [];
        for (const [key, label] of Object.entries(labels)) if (count(run.stats?.[key]) !== null) stats.push(label + " " + count(run.stats[key]));
        row.append(times, node("div", stats.join(" · ") || "该任务未提供此类计数", "run-stats"));
        const diagnostics = generationDiagnostics(run.stats);
        if (diagnostics) row.append(diagnostics);
        const supply = run.stats?.project_supply;
        if (supply && typeof supply === "object") {
          const detail = node("details", undefined, "project-run");
          detail.append(node("summary", "项目帖供应进度"));
          const stages = [["configured_sources", "已配资料源"], ["eligible_candidates", "可进入选题"], ["rank_input", "送入评分"], ["ranked", "评分返回"],
            ["eligible", "通过门槛"], ["selected", "本轮入选"]];
          const flow = node("div", undefined, "project-stages");
          for (const [key, label] of stages) flow.append(node("span", label + " " + (count(supply[key]) ?? "未知")));
          detail.append(flow, node("p", "候选数量不代表合格帖；缺少的阶段显示未知，不补零。", "fine"));
          const rejected = supply.rejection_counts;
          if (rejected && typeof rejected === "object") {
            const labels = { project_source_configuration: "来源配置不完整", project_bundle_path: "资料位置不符合要求",
              project_bundle_size: "资料文件过大", project_bundle_unreadable: "无法读取资料", project_bundle_unavailable: "资料不可用",
              project_bundle_schema: "资料格式不符合要求", project_fields_missing_or_unknown: "资料字段缺失或无效",
              project_sensitive_text: "资料含敏感内容", project_text_incomplete_or_oversize: "原文不完整或过长",
              project_official_domain_mismatch: "官方来源地址不匹配", project_dates_invalid: "资料时间异常",
              project_evidence_expired: "资料过期", project_snapshot_mismatch: "原文与登记校验不一致",
              project_quote_not_in_snapshot: "摘录不在原文中", project_release_status_missing: "缺少发布阶段",
              project_relationship_missing: "缺少合作关系说明", project_duplicate_source: "资料重复",
              cached_snapshot_unavailable: "无法恢复此前资料", project_source_withdrawn: "项目来源已撤回",
              project_snapshot_unavailable: "项目原文记录不可用", project_snapshot_changed_or_expired: "项目原文变化或已过期" };
            const reasons = Object.entries(labels).filter(([key]) => count(rejected[key]) !== null && count(rejected[key]) > 0)
              .map(([key, label]) => label + " " + count(rejected[key]));
            if (reasons.length) detail.append(node("p", "未进入候选：" + reasons.join("；"), "fine"));
          }
          row.append(detail);
        }
        $("runs").append(row);
      }
    } catch (error) { if (requestId !== state.runRequest) return; if (state.authenticated) empty($("runs"), "任务记录暂时不可读取", "可打开 GitHub Actions 查看运行结果。"); handle(error); }
  }
  function trendCategory(body) {
    const groups = [["娱乐文化", /电影|影视|明星|演员|音乐|演唱会|综艺|追剧|票房/], ["游戏体育", /游戏|电竞|比赛|球员|足球|篮球|世界杯/],
      ["加密行业", /比特币|以太|加密|币圈|btc|web3/i], ["消费生活", /消费|生活|旅行|旅游|外卖|房租|价格|购买|手机|数码/], ["工作创作", /职场|工作|上班|下班|创业|程序员|创作者|写作|教育|招聘/],
      ["科技互联网", /(?<![a-z])ai(?![a-z])|科技|模型|开源|互联网|chatgpt|codex|软件/i]];
    return groups.find(([, pattern]) => pattern.test(body))?.[0] || "其他公开讨论";
  }
  function renderHotspots(result) {
    const all = result.records.slice(0, 120).filter(r => r && typeof r.text === "string" && r.text.length <= 25000 && safeSource(r.url));
    const root = $("trends"); root.className = "hotspot-dashboard";
    const summary = node("div", undefined, "hotspot-summary");
    const knownViews = all.filter(r => count(r.metrics?.views) !== null), knownGrowth = all.filter(r => number(r.velocity_per_hour) !== null);
    const measures = [["公开原帖", all.length, "本轮有限采样"], ["已知浏览次数", knownViews.length ? knownViews.reduce((sum,r) => sum + count(r.metrics.views),0).toLocaleString("zh-CN") : "—", knownViews.length + "/" + all.length + " 条有浏览数据，非独立人数"],
      ["正在升温", knownGrowth.length ? knownGrowth.filter(r => r.velocity_per_hour > 0).length : "—", knownGrowth.length + " 条有两次采样依据"], ["话题覆盖", new Set(all.map(r => trendCategory(r.text))).size, "自动分类，仅供浏览"]];
    for (const [label,value,detail] of measures) { const tile = node("article",undefined,"panel hotspot-kpi"); tile.append(node("span",label,"subtle"),node("strong",value),node("small",detail,"fine"));summary.append(tile); }
    root.append(summary);
    const tools = node("div",undefined,"panel hotspot-tools"), category = node("select"), order = node("select");
    category.id = "hotspot-category"; order.id = "hotspot-order"; category.setAttribute("aria-label","看什么"); order.setAttribute("aria-label","怎么排序");
    for (const label of ["全部话题", ...new Set(all.map(r=>trendCategory(r.text)))]) { const option=node("option",label);option.value=label;category.append(option); }
    for (const [value,label] of [["views","浏览量优先"],["velocity_per_hour","真实增速优先"],["reposts","转发量优先"],["replies","讨论量优先"],["created_at","最新原帖"]]) { const option=node("option",label);option.value=value;order.append(option); }
    const categoryLabel=node("label","看什么"), orderLabel=node("label","怎么排序");categoryLabel.append(category);orderLabel.append(order);tools.append(categoryLabel,orderLabel);
    root.append(tools);
    const hint=node("p","按公开数据找传播机会；讨论量包含分歧，热度不等于内容合格。查看和切换不会采集、生成或发布。","fine"); root.append(hint);
    const list=node("div",undefined,"hotspot-list"), live=node("p","","fine");live.setAttribute("aria-live","polite");root.append(live,list);
    function render() {
      list.replaceChildren();
      const key=order.value || "views", metric=r=>key==="created_at" ? Date.parse(r.created_at) : key==="velocity_per_hour" ? number(r.velocity_per_hour) : count(r.metrics?.[key]);
      const selected=all.filter(r=>!category.value || category.value==="全部话题" || trendCategory(r.text)===category.value)
        .sort((a,b)=>(metric(b)??-1)-(metric(a)??-1) || Date.parse(b.created_at)-Date.parse(a.created_at) || String(a.id).localeCompare(String(b.id)));
      live.textContent="显示 "+selected.length+" 条；缺失指标排在已知数据之后。";
      const largest=Math.max(1,...selected.map(r=>metric(r)??0));
      selected.forEach((record,index)=>{
        const card=node("article",undefined,"panel hotspot-card"), head=node("div",undefined,"post-meta");
        head.append(node("span",String(index+1).padStart(2,"0"),"hotspot-rank"),node("span",trendCategory(record.text),"hotspot-tag"),node("span",record.author_handle ? "@"+text(record.author_handle,30) : "公开作者"));card.append(head);
        card.append(node("p",record.text.length>180?record.text.slice(0,180)+"…":record.text,"hotspot-excerpt"));
        if(record.text.length>180){const detail=node("details"),sum=node("summary","完整原帖");detail.append(sum,node("div",record.text,"post-body"));card.append(detail);}
        const counters=node("div",undefined,"trend-metrics");
        for(const [k,label] of [["views","浏览"],["reposts","转发"],["replies","回复"],["likes","喜欢"],["quotes","引用"]]){const cell=node("div",label);cell.append(node("strong",count(record.metrics?.[k])===null?"—":count(record.metrics[k]).toLocaleString("zh-CN")));counters.append(cell);}card.append(counters);
        if(key!=="created_at" && metric(record)!==null){const bar=node("progress");bar.max=largest;bar.value=metric(record);bar.setAttribute("aria-label","当前排序指标，相对本次筛选最高值");card.append(bar);}
        const speed=number(record.velocity_per_hour);
        card.append(node("p",speed===null?"增速待观察 · 尚无可靠的两次计数":"每小时新增互动 "+speed+" · 两次采样实测","hotspot-signal"));
        if(record.growth?.from_observed_at && record.growth?.to_observed_at)card.append(node("p",date(record.growth.from_observed_at)+" → "+date(record.growth.to_observed_at),"fine"));
        card.append(node("p",(record.context_complete?"原文可读 · 事实与内容仍待审核":"上下文不完整 · 不能据此直接生成")+" · "+date(record.created_at),"fine"));
        card.append(sourceLinks("",record.url));list.append(card);
      });
      if(!selected.length)empty(list,"本轮没有可显示的原帖","等待下一轮正常采样，页面不会额外抓取。");
    }
    category.addEventListener("change",render);order.addEventListener("change",render);render();
  }
  async function loadTrends() {
    const requestId = ++state.trendRequest;
    $("trend-title").textContent = "正在读取采样状态"; $("trend-info").textContent = ""; $("trends").replaceChildren();
    try {
      const response = await request("/api/trends");
      if (!state.authenticated || requestId !== state.trendRequest) return;
      const result = response.result;
      if (!result || typeof result !== "object") throw new APIError(500);
      const names = { disabled: "热点显示尚未连接", missing_credentials: "热点读取尚未接入", not_sampled: "尚无真实热点样本", expired: "热点样本已过期", invalid_snapshot: "采样依据暂不可用", failed: "最近采样未完成", unavailable: "热点状态暂不可用", sampled: "X 热点观察", collecting: "正在采样，请稍后刷新", cooldown_active: "采集冷却中", connection_unavailable: "采集连接暂不可用", discovery_only: "只有索引线索，尚无原帖依据", duplicate_sample_skipped: "本轮已处理，未取得新样本", concurrent_run_skipped: "已有采集正在运行" };
      $("trend-title").textContent = names[result.status] || "尚无可用热点样本";
      $("trend-info").textContent = text(result.scope, 300) + (result.observed_at ? " · 采样于 " + date(result.observed_at) : " · 当前没有可显示的真实热度依据");
      if (result.status === "disabled") $("trend-info").textContent = "本页尚未绑定采集配置；不代表云端采集已关闭，请查看运行记录。";
      if (result.status !== "sampled" || !Array.isArray(result.records)) return;
      renderHotspots(result);

    } catch (error) { if (requestId !== state.trendRequest) return; $("trend-title").textContent = "热点状态暂不可用"; handle(error); }
  }
  async function visibleData() {
    if (!state.authenticated) return;
    if (state.view === "overview") await loadNextQueued();
    else if (state.view === "posts") await loadPosts();
    else if (state.view === "runs") await loadRuns();
    else if (state.view === "trends") await loadTrends();
    else if (state.view === "settings") await loadDeployment();
  }
  async function loadDeployment() {
    const requestId = ++state.deploymentRequest;
    const summary = $("deployment-summary"), details = $("deployment-details");
    summary.textContent = "正在读取部署状态…"; details.replaceChildren();
    try {
      const result = await request("/api/deployment");
      if (!state.authenticated || requestId !== state.deploymentRequest) return;
      const d = result.deployment || {};
      const labels = { idle: "线上版本已同步", debouncing: "等待连续提交稳定", validating: "新版正在隔离验证", waiting_for_worker: "等待发帖任务结束", deployed: "新版已上线", failed: "新版部署失败，查看原因", manual_review_required: "高风险变化等待人工审查", rolled_back: "已回退上一版本", rollback_failed: "回退异常，需要人工核查", check_failed: "版本检查失败", blocked: "部署暂停等待核查", interrupted: "部署中断，等待恢复", superseded: "已发现更新的提交", unknown: "尚无可信部署记录" };
      summary.textContent = (labels[d.status] || labels.unknown) + (d.stale ? " · 状态已过期或尚未核实" : "");
      for (const [key, label] of [["latest_sha", "GitHub main"], ["online_sha", "服务器线上"], ["previous_sha", "上一版本"]]) {
        const line = node("p", label + "：");
        if (typeof d[key] === "string" && /^[0-9a-f]{40}$/.test(d[key])) {
          const link = node("a", d[key].slice(0, 12)); link.href = "https://github.com/lesanderst2of-hash/x-/commit/" + d[key]; link.target = "_blank"; link.rel = "noopener noreferrer"; line.append(link);
        } else line.append(node("span", "未核实"));
        details.append(line);
      }
      for (const [key, label] of [["last_checked_at", "最近检查"], ["last_attempted_at", "最近部署尝试"], ["last_deployed_at", "最近成功上线"]]) details.append(node("p", label + "：" + (d[key] ? date(d[key]) : "暂无记录")));
      const errors = { github_unavailable: "GitHub 版本读取失败", credentials_missing: "缺少已批准的只读凭据", download_failed: "下载失败", archive_invalid: "源码包校验失败", protected_change: "数据库、依赖、配置或权限变化需审查", verification_failed: "离线验证失败", post_health_failed: "切换后健康检查失败", rollback_failed: "旧版健康检查也未通过", interrupted: "部署进程中断", configuration_changed: "验证期间生产配置发生变化", external_release_change: "检测到其他发布修改", baseline_unverified: "原有版本身份未核实", configuration_invalid: "部署配置无效", worker_state_unknown: "发帖任务状态未核实", disk_space_low: "发布目录空间不足" };
      if (errors[d.last_error]) details.append(node("p", "失败原因：" + errors[d.last_error]));
      const rollback = { succeeded: "成功", failed: "失败，等待人工处理", not_needed: "无需回退" };
      if (rollback[d.rollback]) details.append(node("p", "回退结果：" + rollback[d.rollback]));
    } catch (error) {
      if (requestId !== state.deploymentRequest) return;
      summary.textContent = "部署状态暂时不可读取"; details.replaceChildren(); handle(error);
    }
  }
  async function refresh() {
    if (state.loading || state.mutating) return;
    state.loading = true; state.controlFresh = false; connection("正在同步", "loading", "读取当前页面的云端记录"); updateButtons();
    try {
      await session();
      await loadOverview();
      connection("已读取云端", "ok", "当前页面读取成功，任务状态以对应记录为准");
      if (state.authenticated) { $("notice").classList.add("hidden"); await visibleData(); }
    } catch (error) {
      state.controlFresh = false;
      if (state.authenticated && state.confirmedControl) {
        renderConfirmedControl(state.confirmedControl);
        handle(error, confirmedRefreshMessage(state.confirmedControl.action));
      }
      else if (state.authenticated) {
        state.overview = null; renderControl(null);
        handle(error, "生产数据库暂时不可用，请稍后刷新。未提供的数据不会显示为零。");
      }
      else if (error instanceof APIError && [401, 403].includes(error.status)) deny(error.status, error.loginUrl);
      else { connection("连接待核对", "warning", "网络或云端暂时不可用"); $("auth-heading").textContent = "暂时无法核验登录"; $("auth-message").textContent = "请检查网络或云端配置，再重新核验。"; $("auth-retry").classList.remove("hidden"); }
    } finally { state.loading = false; updateButtons(); }
  }
  async function control(action) {
    if (!state.authenticated || state.mutating || state.loading || !state.controlFresh
        || !["pause", "resume"].includes(action) || state.overview?.control?.paused !== (action === "resume")) return;
    state.mutating = true; updateButtons();
    try {
      let acknowledgment;
      try {
        // A new Access JWT rotates CSRF. Read a current session before each write;
        // never retry the write automatically if its outcome is unknown.
        await session();
        acknowledgment = controlAcknowledgment(await request("/api/control", { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": state.csrf }, body: JSON.stringify({ action }) }, 200), action);
      } catch (error) {
        if (error instanceof APIError && [401, 403].includes(error.status)) handle(error);
        else if (error instanceof APIError && error.status === 409 && error.code) {
          notice(error.code === "worker_active" ? "自动任务正在运行，本次操作未执行。等任务结束后手动重试；不会自动重复提交。" : "存在提交结果尚未确认的帖子，本次恢复未执行。请先核对 Buffer 和生产记录。", true);
        }
        else {
          state.controlFresh = false; state.confirmedControl = null; state.overview = null; renderControl(null);
          notice("操作结果尚未确认。请先刷新状态核对，再决定是否操作；不会自动重试提交。", true);
        }
        return;
      }
      if (!state.authenticated) return;
      state.controlFresh = false;
      state.confirmedControl = { action, control: acknowledgment };
      renderConfirmedControl(state.confirmedControl);
      try {
        await loadOverview();
        if (!state.authenticated) return;
        if (!state.controlFresh) throw new APIError(500);
        if (state.overview.control.paused !== (action === "pause")) notice("本次" + (action === "pause" ? "暂停" : "恢复") + "已确认；读取到的最新开关状态与本次操作不同，请先核对最新状态。", true);
        else notice(action === "pause" ? "数据库已暂停新提交。Buffer 已排期的帖子不会同时暂停。" : "数据库已恢复新提交。请同时核对 GitHub 运行开关和 Buffer 队列状态。");
      } catch (error) {
        if (error instanceof APIError && [401, 403].includes(error.status)) handle(error);
        else if (state.authenticated) {
          state.controlFresh = false;
          state.confirmedControl = { action, control: acknowledgment };
          renderConfirmedControl(state.confirmedControl);
          notice(confirmedRefreshMessage(action), true);
        }
      }
    } finally { state.mutating = false; updateButtons(); }
  }

  function selectView(view) {
    if (!Object.hasOwn(viewNames, view)) return;
    state.view = view;
    for (const item of document.querySelectorAll(".nav")) { const selected = item.dataset.view === view; item.classList.toggle("active", selected); if (selected) item.setAttribute("aria-current", "page"); else item.removeAttribute("aria-current"); }
    for (const name of Object.keys(viewNames)) $("view-" + name).classList.toggle("hidden", name !== view);
    $("breadcrumb").textContent = viewNames[view];
  }
  for (const button of document.querySelectorAll(".nav")) button.addEventListener("click", async () => {
    selectView(button.dataset.view);
    window.history?.replaceState(null, "", "#" + state.view);
    if (state.authenticated) await visibleData();
  });
  window.addEventListener("hashchange", async () => { const view = window.location.hash?.slice(1); if (!Object.hasOwn(viewNames, view)) return; selectView(view); if (state.authenticated) await visibleData(); });
  function markStale() {
    state.readEpoch += 1; state.controlFresh = false; state.nextRequest += 1; state.deploymentRequest += 1; state.postRequest += 1; state.runRequest += 1; state.trendRequest += 1;
    connection("需要刷新", "warning", "页面已离开或网络变化，请刷新后再操作"); updateButtons();
  }
  document.addEventListener("visibilitychange", () => { if (document.hidden) markStale(); });
  window.addEventListener("offline", markStale);
  for (const button of document.querySelectorAll(".tab")) button.addEventListener("click", async () => {
    if (!postNames[button.dataset.status]) return;
    state.postStatus = button.dataset.status;
    for (const item of document.querySelectorAll(".tab")) { item.classList.toggle("active", item === button); item.setAttribute("aria-selected", String(item === button)); }
    if (state.authenticated) await loadPosts();
  });
  $("refresh").addEventListener("click", refresh);
  $("auth-retry").addEventListener("click", refresh);
  $("pause").addEventListener("click", () => control("pause"));
  $("resume").addEventListener("click", () => control("resume"));
  selectView(Object.hasOwn(viewNames, window.location.hash?.slice(1)) ? window.location.hash.slice(1) : "overview");
  updateButtons();
  refresh();
})();
