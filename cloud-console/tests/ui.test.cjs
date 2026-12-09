"use strict";
// Isolated DOM fixtures only: no live Cloudflare, database, AI or Buffer calls.
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const { parseHTML } = require(process.env.CLOUD_UI_DOM_MODULE || "linkedom");
const assets = path.join(__dirname, "../assets");
const html = fs.readFileSync(path.join(assets, "index.html"), "utf8");
const script = fs.readFileSync(path.join(assets, "app.js"), "utf8");
const clone = (value) => JSON.parse(JSON.stringify(value));
const body = '<img src=x onerror="alert(1)"> 一条经过审核的真实记录格式夹具。\nhttps://example.com/original\nhttps://name:password@example.com/private\nhttps://example.com/private?token=secret\nhttp://example.com/insecure\njavascript:alert(1)';
const now = "2026-10-13T01:17:00+00:00";
const futureDue = "2026-10-13T01:43:00+00:00";
class FixtureDate extends Date {
  constructor(...args) { super(...(args.length ? args : [now])); }
  static now() { return Date.parse(now); }
}

function browser(options = {}) {
  const { document, window } = parseHTML(html);
  window.location = { origin: "https://console.example.com", href: "https://console.example.com/", hash: options.hash || "" };
  const calls = [], copied = [], manualTimers = new Map(); let timerId = 0, bodyHolds = 0, postReadIndex = 0, releasePost = null;
  let csrf = "fixture-session-one", paused = options.initialPaused === true, authenticated = options.authenticated !== false;
  let nextSessionError = null, postError = options.postError || null;
  const nextOverviewErrors = [];
  let nextQueuedError = options.queuedReadError || null, nextPostsError = null, queuedReads = 0, releaseQueued = null;
  const overview = () => ({ control: options.noDatabase ? null : { paused, reason: "operator", updated_at: now },
    counts: options.noDatabase ? {} : { ready: 1, queued: 2, published: 3, sending: options.sending || 0, uncertain: options.uncertain || 0 },
    usage: options.noDatabase ? {} : { day: { effective_usd: .031234, calls: 1, unconfirmed: 0 }, month: { effective_usd: .094794, calls: 4, unconfirmed: 1 } },
    timezone: "Asia/Shanghai", observed_at: now,
    schedule: options.noDatabase ? null : { mode: options.scheduleMode || "random_daily", timezone: "Asia/Shanghai", daily_target: options.scheduleMode === "fixed" ? 3 : 15, days: [
      { date: "2026-10-13", slots: ["01:29", "03:11", "04:37"],
        ...(options.noQuietMetadata ? {} : { quiet_window: options.scheduleMode === "fixed" ? null : { start: "08:12", end: "13:12", duration_minutes: 300 } }) },
      { date: "2026-10-14", slots: options.scheduleMode === "fixed" ? ["01:29", "03:11", "04:37"] : ["01:08", "02:52", "04:22"],
        ...(options.noQuietMetadata ? {} : { quiet_window: options.scheduleMode === "fixed" ? null : { start: "19:00", end: "24:00", duration_minutes: 300 } }) },
    ] } });
  async function fetch(url, request = {}) {
    calls.push({ url, request });
    let status = 200, result;
    if (url === "/api/session") {
      if (nextSessionError) { status = nextSessionError; nextSessionError = null; result = { error: "blocked", login_url: "https://evil.example/login" }; }
      else if (!authenticated) { status = options.deniedStatus || 401; result = { error: "login required", login_url: options.loginUrl || "/login" }; }
      else result = { authenticated: true, identity: { email: "owner@example.com" }, csrf_token: csrf };
    } else if (url === "/api/overview") {
      if (nextOverviewErrors.length) { status = nextOverviewErrors.shift(); result = { error: "untrusted private refresh failure detail" }; }
      else result = overview();
    }
    else if (url.startsWith("/api/posts?status=")) {
      const wanted = url.split("=")[1];
      result = { status: wanted, posts: [{ id: "fixture", topic: '<svg onload="alert(1)">', text: body, status: wanted, quality_score: 92, generated_at: now, expires_at: now, due_at: wanted === "queued" ? futureDue : null, published_at: wanted === "published" ? now : null,
        media: [{ type: "image", url: "https://cdn.example.org/photo.jpg", source_url: "https://example.com/original" },
          { type: "video", url: "javascript:alert(1)", source_url: "https://example.com/original" },
          { type: "image", url: "https://cdn.example.org/private.jpg?token=secret", source_url: "https://example.com/original" }],
        media_delivery: wanted === "ready" || options.missingMediaReceipt ? undefined : { status: "text_fallback", reason: "media_rejected" } },
        { id: "unreviewed", topic: "未审核中间稿", text: "不能展示为合格备选", status: "drafted", quality_score: null }] };
      if (wanted === "ready") {
        const readNo=++postReadIndex;
        if(options.postSnapshots?.[readNo-1])result.posts=options.postSnapshots[readNo-1];
        if(options.holdPostNumber===readNo)await new Promise(resolve=>{releasePost=resolve;});
      }
      if (wanted === "queued") {
        const queueNo = ++queuedReads;
        if (Object.hasOwn(options, "queuedRows")) result.posts = options.queuedRows;
        if (options.queuedSnapshots?.[queueNo - 1]) result.posts = options.queuedSnapshots[queueNo - 1];
        if (options.noDatabase || nextQueuedError) { status = nextQueuedError || 503; nextQueuedError = null; result = { error: "private queued read failure" }; }
        if (options.holdQueuedNumber === queueNo) await new Promise(resolve => { releaseQueued = resolve; });
      } else if (nextPostsError) { status = nextPostsError; nextPostsError = null; result = { error: "private post read denial" }; }
    } else if (url === "/api/runs") result = { runs: options.runs || [{ id: "fixture", status: "complete", started_at: now, finished_at: now, stats: { generated: 1, submitted: 0, queue_size: 2, x_sample_count: 10, x_requests_completed: 2 } }] };
    else if (url === "/api/trends") result = options.trends || { result: { status: "not_sampled", scope: "币圈、华人博主、互联网趣事", observed_at: null, records: [] } };
    else if (url === "/api/deployment") result = { deployment: options.deployment || { status: "unknown", stale: true } };
    else if (url === "/api/control") {
      if (postError === "network") throw new Error("untrusted private failure detail");
      if (postError === "forbidden") { status = 403; result = { error: "private auth detail" }; }
      else if (postError === "unauthorized") { status = 401; result = { error: "private auth detail" }; }
      else if (postError === "busy") { status = 409; result = { error: "private lock detail", code: "worker_active" }; }
      else {
        assert.equal(request.headers["X-CSRF-Token"], csrf); paused = JSON.parse(request.body).action === "pause";
        result = { control: { paused, reason: "operator", updated_at: now }, notice: "只控制新的提交；Buffer 已排队帖子仍按原计划处理。" };
        if (Object.hasOwn(options, "controlResponse")) result = options.controlResponse;
        status = options.postSuccessStatus || 200;
        nextOverviewErrors.push(...(options.postOverviewErrors || []));
      }
    } else throw new Error("Unexpected network call: " + url);
    return { ok: status < 400, status, type: "basic", headers: { get: () => "application/json" }, json: async () => { if (options.holdJSON === url && bodyHolds++ === 0) return new Promise(() => {}); return clone(result); } };
  }
  const context = vm.createContext({ document, window, fetch, navigator: { clipboard: { writeText: async (value) => copied.push(value) } }, URL, Intl, Date: FixtureDate, Number, Object, String, Set, JSON, Error, Array, AbortController, clearTimeout: id => { manualTimers.delete(id); clearTimeout(id); }, setTimeout: (fn, ms) => { if(options.manualTimers){manualTimers.set(++timerId,fn);return timerId;} const timer = setTimeout(fn, ms); timer.unref(); return timer; } });
  vm.runInContext(script, context);
  const flush = () => new Promise((resolve) => setTimeout(resolve, 15));
  const click = async (selector) => { document.querySelector(selector).click(); await flush(); };
  return { document, window, calls, copied, flush, click, expire: () => { for(const fn of [...manualTimers.values()]) fn(); }, pendingTimers: () => manualTimers.size, releasePost:()=>{assert.ok(releasePost);releasePost();}, rotate: (next = "fixture-session-two") => { csrf = next; }, denyNext: (status) => { nextSessionError = status; },
    queuedError: status => { nextQueuedError = status; }, postsError: status => { nextPostsError = status; }, releaseQueued: () => { assert.ok(releaseQueued); releaseQueued(); } };
}

(async () => {
  const checks = [];
  {
    const fixture = browser({ hash: "#runs", runs: ["preflight_complete", "deferred", "failed"].map(status =>
      ({ id: status, status, started_at: now, finished_at: now, stats: { generated: 0, submitted: 0 } })) });
    await fixture.flush();
    assert.deepEqual([...fixture.document.querySelectorAll("#runs .run-status")].map(row => row.textContent),
      ["预检完成", "暂缓执行", "失败"]);
    assert.equal(fixture.document.querySelectorAll("#runs .run-row").length, 3);
    checks.push("preflight_label_and_read_failures_remain_visible");
  }
  {
    const fixture = browser({ authenticated: false, loginUrl: "https://evil.example/login" }); await fixture.flush();
    assert.equal(fixture.calls.length, 1);
    assert.equal(fixture.calls[0].url, "/api/session");
    assert.equal(fixture.document.getElementById("production-app").classList.contains("hidden"), true);
    assert.equal(fixture.document.getElementById("login-link").getAttribute("href"), "/");
    assert.equal(fixture.document.getElementById("pause").disabled, true);
    assert.equal(fixture.document.getElementById("posts").textContent, "");
    await fixture.click('.nav[data-view="posts"]');
    assert.equal(fixture.calls.length, 1); checks.push("unauthenticated_has_no_production_reads_and_same_origin_login_only");
  }
  {
    const fixture = browser({ authenticated: false, deniedStatus: 403 }); await fixture.flush(); await fixture.flush();
    assert.match(fixture.document.getElementById("auth-heading").textContent, /未获授权/);
    assert.equal(fixture.calls.length, 1); checks.push("forbidden_does_not_loop");
  }
  {
    const fixture = browser(); await fixture.flush();
    const doc = fixture.document;
    assert.equal(doc.getElementById("count-ready").textContent, "1");
    assert.equal(doc.getElementById("count-queued").textContent, "2");
    assert.equal(doc.getElementById("cost-month").textContent, "$0.094794");
    assert.match(doc.getElementById("usage-note").textContent, /1 笔未确认/);
    assert.match(doc.getElementById("control-title").textContent, /允许安排新帖/);
    assert.equal(doc.getElementById("pause").classList.contains("hidden"), false);
    assert.equal(doc.getElementById("resume").classList.contains("hidden"), true);
    assert.equal(doc.querySelectorAll(".schedule-day").length, 2);
    assert.match(doc.getElementById("schedule").textContent, /01:29.*03:11.*明天/s);
    assert.equal(doc.getElementById("schedule-heading").textContent, "每日随机计划");
    assert.match(doc.getElementById("schedule").textContent, /每天重新生成随机时间/);
    assert.match(doc.querySelectorAll(".schedule-day")[0].textContent, /不发帖时段：08:12–13:12 · 连续 5 小时/);
    assert.match(doc.querySelectorAll(".schedule-day")[1].textContent, /不发帖时段：19:00–24:00 · 连续 5 小时/);
    assert.equal(doc.getElementById("schedule-timezone").textContent, "上海时间");
    await fixture.click('.nav[data-view="posts"]');
    assert.equal(doc.querySelectorAll(".post-card").length, 1);
    assert.equal(doc.querySelector("#posts img"), null);
    assert.equal(doc.querySelector("#posts svg"), null);
    assert.match(doc.getElementById("posts").textContent, /<img src=x/);
    assert.doesNotMatch(doc.getElementById("posts").textContent, /未审核中间稿/);
    const sources = doc.querySelectorAll("#posts .source-links a");
    assert.equal(sources.length, 1); assert.equal(sources[0].getAttribute("href"), "https://example.com/original");
    const media = doc.querySelectorAll("#posts .media-links a");
    assert.deepEqual([...media].map(link => link.getAttribute("href")), ["https://cdn.example.org/photo.jpg", "https://example.com/original"]);
    assert.equal(doc.querySelector("#posts video"), null);
    assert(fixture.calls.every(call => call.url.startsWith("/api/")));
    await fixture.click("#posts .panel-foot button"); assert.deepEqual(fixture.copied, [body]);
    await fixture.click('.nav[data-view="runs"]');
    assert.match(doc.getElementById("runs").textContent, /生成 1.*提交 0.*排队 2.*公开样本 10.*读取完成 2/s);
    checks.push("actual_counts_fees_and_plan_visible_full_text_safe_unreviewed_and_secret_links_excluded");
    fixture.rotate(); await fixture.click("#pause");
    const writes = fixture.calls.filter((call) => call.url === "/api/control");
    assert.equal(writes.length, 1);
    assert.equal(writes[0].request.headers["X-CSRF-Token"], "fixture-session-two");
    assert.equal(JSON.parse(writes[0].request.body).action, "pause");
    assert.equal(writes[0].request.credentials, "same-origin");
    assert.match(doc.getElementById("notice").textContent, /Buffer 已排期.*不会同时暂停/);
    assert.equal(doc.getElementById("pause").disabled, true);
    assert.equal(doc.getElementById("resume").disabled, false);
    assert.equal(doc.getElementById("pause").classList.contains("hidden"), true);
    assert.equal(doc.getElementById("resume").classList.contains("hidden"), false);
    checks.push("pause_refreshes_csrf_once_and_only_changes_new_submission_gate");
    fixture.rotate("fixture-session-three"); await fixture.click("#resume");
    const roundtrip = fixture.calls.filter((call) => call.url === "/api/control");
    assert.equal(roundtrip.length, 2);
    for (const [index, expected] of [{ action: "pause", csrf: "fixture-session-two" }, { action: "resume", csrf: "fixture-session-three" }].entries()) {
      const { url, request } = roundtrip[index];
      assert.equal(url, "/api/control");
      assert.equal(request.method, "POST");
      assert.equal(request.mode, "cors");
      assert.equal(request.credentials, "same-origin");
      assert.equal(request.redirect, "manual");
      assert.equal(request.cache, "no-store");
      assert.equal(request.headers.Accept, "application/json");
      assert.equal(request.headers["Content-Type"], "application/json");
      assert.equal(request.headers["X-CSRF-Token"], expected.csrf);
      assert.deepEqual(JSON.parse(request.body), { action: expected.action });
      // The real browser generates Origin; a mock must not pretend to do so.
      assert.equal(Object.keys(request.headers).some(key => key.toLowerCase() === "origin"), false);
    }
    assert.equal(doc.getElementById("pause").disabled, false);
    assert.equal(doc.getElementById("resume").disabled, true);
    assert.match(doc.getElementById("notice").textContent, /已恢复新提交/);
    checks.push("pause_resume_send_cors_with_same_origin_credentials_manual_redirect_and_fresh_csrf_without_forged_origin");
    fixture.denyNext(401); await fixture.click("#refresh");
    assert.equal(doc.getElementById("posts").textContent, "");
    assert.equal(doc.getElementById("identity").textContent, "");
    assert.equal(doc.getElementById("cost-month").textContent, "—");
    checks.push("expired_login_removes_previously_visible_private_content");
  }
  {
    const fixture = browser({ scheduleMode: "fixed" }); await fixture.flush();
    assert.equal(fixture.document.getElementById("schedule-heading").textContent, "每日固定计划");
    assert.match(fixture.document.getElementById("schedule").textContent, /按配置的固定时间执行/);
    assert.doesNotMatch(fixture.document.getElementById("schedule").textContent, /每天重新生成随机时间/);
    assert.doesNotMatch(fixture.document.getElementById("schedule").textContent, /不发帖时段/);
    assert.equal(fixture.document.querySelectorAll(".schedule-day").length, 2);
    checks.push("fixed_schedule_does_not_claim_daily_randomization");
  }
  {
    const fixture = browser({ noQuietMetadata: true }); await fixture.flush();
    assert.equal(fixture.document.querySelectorAll(".schedule-day").length, 2);
    assert.match(fixture.document.getElementById("schedule").textContent, /01:29.*03:11.*明天/s);
    assert.doesNotMatch(fixture.document.getElementById("schedule").textContent, /不发帖时段：|连续 5 小时|undefined/);
    checks.push("schedule_without_quiet_metadata_keeps_existing_slots");
  }
  {
    const fixture = browser({ noDatabase: true }); await fixture.flush();
    assert.match(fixture.document.getElementById("control-title").textContent, /未确认/);
    assert.equal(fixture.document.getElementById("count-ready").textContent, "—");
    assert.equal(fixture.document.getElementById("pause").disabled, true);
    assert.equal(fixture.document.getElementById("resume").disabled, true);
    assert.match(fixture.document.getElementById("schedule").textContent, /不生成近似时间表/);
    await fixture.click('.nav[data-view="trends"]');
    assert.match(fixture.document.getElementById("trend-title").textContent, /尚无真实/);
    assert.equal(fixture.document.getElementById("trends").textContent, "");
    checks.push("missing_database_and_hotspot_evidence_have_no_fictional_counts_or_records");
  }
  {
    const fixture = browser({ postError: "network" }); await fixture.flush(); await fixture.click("#pause"); await fixture.flush();
    assert.equal(fixture.calls.filter((call) => call.url === "/api/control").length, 1);
    assert.match(fixture.document.getElementById("notice").textContent, /结果尚未确认.*不会自动重试/);
    assert.equal(fixture.document.getElementById("pause").disabled, true);
    assert.equal(fixture.document.getElementById("resume").disabled, true);
    assert.doesNotMatch(fixture.document.body.textContent, /untrusted private failure detail/);
    checks.push("unknown_write_outcome_stops_without_retry_or_raw_error_leak");
  }
  {
    const fixture = browser({ postError: "busy" }); await fixture.flush(); await fixture.click("#pause"); await fixture.flush();
    assert.equal(fixture.calls.filter((call) => call.url === "/api/control").length, 1);
    assert.match(fixture.document.getElementById("notice").textContent, /正在运行.*未执行.*手动重试/);
    assert.doesNotMatch(fixture.document.body.textContent, /private lock detail|结果尚未确认/);
    checks.push("known_worker_conflict_is_not_presented_as_unknown_write_outcome");
  }
  {
    for (const action of ["pause", "resume"]) {
      const fixture = browser({ initialPaused: action === "resume", postOverviewErrors: [503, 503] }); await fixture.flush();
      await fixture.click("#" + action); await fixture.flush();
      const doc = fixture.document, label = action === "pause" ? "暂停" : "恢复";
      assert.equal(fixture.calls.filter(call => call.url === "/api/control").length, 1);
      assert.equal(doc.getElementById("control-title").textContent, "本次" + label + "已确认");
      assert.match(doc.getElementById("notice").textContent, new RegExp("本次" + label + "已确认；当前状态刷新失败，请手动刷新"));
      assert.doesNotMatch(doc.body.textContent, /操作结果尚未确认|untrusted private refresh failure detail/);
      assert.equal(doc.getElementById("pause").disabled, true);
      assert.equal(doc.getElementById("resume").disabled, true);
      assert.equal(doc.getElementById("refresh").disabled, false);
      // Linkedom dispatches even a disabled button click: the action guard must also refuse it.
      await fixture.click(action === "pause" ? "#resume" : "#pause");
      assert.equal(fixture.calls.filter(call => call.url === "/api/control").length, 1);
      await fixture.click("#refresh");
      assert.equal(doc.getElementById("control-title").textContent, "本次" + label + "已确认");
      assert.equal(doc.getElementById("pause").disabled, true);
      assert.equal(doc.getElementById("resume").disabled, true);
      await fixture.click("#refresh");
      assert.equal(doc.getElementById(action === "pause" ? "resume" : "pause").disabled, false);
      assert.equal(fixture.calls.filter(call => call.url === "/api/control").length, 1);
    }
    checks.push("confirmed_pause_resume_survive_overview_503_and_block_writes_until_manual_state_verification");
  }
  {
    const valid = { control: { paused: true, reason: "operator", updated_at: now }, notice: "confirmed" };
    const bad = [
      null, { control: { paused: true } }, { ...valid, control: { ...valid.control, paused: "true" } },
      { ...valid, control: { ...valid.control, paused: false } },
      { ...valid, control: { ...valid.control, updated_at: "2026-02-30T01:17:00Z" } },
      { ...valid, control: { ...valid.control, updated_at: "2026-10-13T01:17:00+08:00" } },
      { ...valid, control: { ...valid.control, reason: null } }, { ...valid, notice: {} },
      { ...valid, unexpected: "private diagnostic" }, { ...valid, control: { ...valid.control, extra: "private diagnostic" } },
    ];
    for (const controlResponse of bad) {
      const fixture = browser({ controlResponse }); await fixture.flush(); await fixture.click("#pause"); await fixture.flush();
      assert.equal(fixture.calls.filter(call => call.url === "/api/control").length, 1);
      assert.equal(fixture.calls.filter(call => call.url === "/api/overview").length, 1);
      assert.match(fixture.document.getElementById("notice").textContent, /操作结果尚未确认.*不会自动重试/);
      assert.doesNotMatch(fixture.document.getElementById("control-title").textContent, /本次暂停已确认/);
      assert.equal(fixture.document.getElementById("pause").disabled, true);
      assert.equal(fixture.document.getElementById("resume").disabled, true);
      assert.doesNotMatch(fixture.document.body.textContent, /private diagnostic/);
    }
    const fixture = browser({ controlResponse: { ...valid, control: { ...valid.control, updated_at: "2026-10-13T01:17:00.000Z" } } });
    await fixture.flush(); await fixture.click("#pause");
    assert.match(fixture.document.getElementById("notice").textContent, /数据库已暂停新提交/);
    const accepted = browser({ postSuccessStatus: 202 }); await accepted.flush(); await accepted.click("#pause");
    assert.match(accepted.document.getElementById("notice").textContent, /操作结果尚未确认/);
    assert.equal(accepted.calls.filter(call => call.url === "/api/control").length, 1);
    assert.equal(accepted.document.getElementById("pause").disabled, true);
    assert.equal(accepted.document.getElementById("resume").disabled, true);
    checks.push("control_ack_requires_exact_shape_matching_action_and_valid_standard_utc_timestamp");
  }
  {
    for (const status of [401, 403]) {
      const fixture = browser({ postOverviewErrors: [status] }); await fixture.flush(); await fixture.click('.nav[data-view="posts"]');
      assert.notEqual(fixture.document.getElementById("posts").textContent, "");
      await fixture.click("#pause"); await fixture.flush();
      const doc = fixture.document;
      assert.equal(fixture.calls.filter(call => call.url === "/api/control").length, 1);
      assert.equal(doc.getElementById("production-app").classList.contains("hidden"), true);
      assert.equal(doc.getElementById("posts").textContent, "");
      assert.equal(doc.getElementById("identity").textContent, "");
      assert.equal(doc.getElementById("cost-month").textContent, "—");
      assert.doesNotMatch(doc.getElementById("control-title").textContent, /已确认/);
      assert.equal(doc.getElementById("pause").disabled, true);
      assert.equal(doc.getElementById("resume").disabled, true);
      await fixture.flush();
      assert.equal(fixture.calls.filter(call => call.url === "/api/control").length, 1);
    }
    checks.push("expired_or_forbidden_overview_after_confirmed_write_clears_private_content_without_repeating_write");
  }
  {
    const fixture = browser({ postError: "unauthorized" }); await fixture.flush(); await fixture.click('.nav[data-view="posts"]');
    await fixture.click("#pause"); await fixture.flush();
    assert.equal(fixture.document.getElementById("posts").textContent, "");
    assert.equal(fixture.document.getElementById("identity").textContent, "");
    assert.equal(fixture.document.getElementById("production-app").classList.contains("hidden"), true);
    assert.equal(fixture.calls.filter(call => call.url === "/api/control").length, 1);
    checks.push("unauthorized_write_clears_private_content_and_does_not_claim_confirmation");
  }
  {
    const fixture = browser(); await fixture.flush();
    const doc = fixture.document;
    assert.equal(doc.querySelector(".sidebar"), null);
    assert.equal(doc.querySelectorAll(".app-header .nav").length, 5);
    assert.equal(doc.getElementById("breadcrumb").textContent, "首页");
    assert.equal(doc.querySelectorAll("#view-overview .disclosure").length, 2);
    assert.equal(Array.from(doc.querySelectorAll("#view-overview .disclosure")).some(element => element.hasAttribute("open")), false);
    assert.match(doc.getElementById("count-published").parentElement.textContent, /累计已发布/);
    assert.equal(doc.querySelectorAll("#view-overview a[href*='github.com']").length, 0);
    assert.equal(doc.getElementById("pause").classList.contains("hidden"), false);
    assert.equal(doc.getElementById("resume").classList.contains("hidden"), true);
    await fixture.click('.nav[data-view="posts"]');
    const full = doc.querySelector("#posts .post-full");
    assert.ok(full); assert.equal(full.hasAttribute("open"), false);
    assert.equal(full.querySelector(".post-body").textContent, body);
    await fixture.click('.tab[data-status="queued"]');
    assert.match(doc.querySelector("#posts .post-media").textContent, /仅正文与来源链接.*素材未能附上/s);
    assert.equal(doc.querySelector("#posts .media-links a").getAttribute("href"), "https://cdn.example.org/photo.jpg");
    checks.push("compact_home_has_one_available_control_secondary_disclosures_and_full_post_details");
  }
  {
    const fixture = browser({ missingMediaReceipt: true }); await fixture.flush();
    await fixture.click('.nav[data-view="posts"]');
    assert.equal(fixture.document.querySelector("#posts .media-state").textContent, "待附加");
    for (const status of ["queued", "published"]) {
      await fixture.click('.tab[data-status="' + status + '"]');
      assert.equal(fixture.document.querySelector("#posts .media-state").textContent, "素材状态未确认");
    }
    assert(fixture.calls.every(call => !call.request.method || call.request.method === "GET"));
    checks.push("submitted_posts_without_media_receipts_show_unknown_delivery_without_resubmitting");
  }
  {
    const complete = '<script>不能执行</script> 这是一条完整未来正文。' + "原文不能被截断。".repeat(70) + "\nhttps://example.com/original";
    const row = (id, text, due_at) => ({ id, text, due_at, status: "queued" });
    const fixture = browser({ queuedRows: [
      row("newer-generated-but-later-due", "较晚帖子", "2026-10-13T02:20:00Z"),
      row("overdue", "已过排期的旧帖子", "2026-10-13T01:10:00Z"),
      row("missing-date", "时间未知帖子", null),
      row("earliest-future", complete, "2026-10-13T01:20:00Z"),
    ] }); await fixture.flush();
    const doc = fixture.document;
    assert.equal(doc.getElementById("next-time").textContent, "今天 09:20");
    assert.match(doc.getElementById("next-status").textContent, /上海时间/);
    assert.match(doc.getElementById("next-date").textContent, /2026\/10\/13 09:20:00/);
    assert.equal(doc.getElementById("next-heading").textContent, "已知未来排期");
    assert.match(doc.getElementById("next-status").textContent, /不完整.*不能确认全部排期先后/);
    assert.equal(doc.getElementById("next-fulltext").textContent, complete);
    assert.equal(doc.querySelector("#next-fulltext script"), null);
    assert.ok(doc.getElementById("next-preview").textContent.length < complete.length);
    assert.match(doc.getElementById("next-preview").textContent, /…$/);
    assert.doesNotMatch(doc.getElementById("next-preview").textContent, /较晚帖子|已过排期的旧帖子|时间未知帖子/);
    assert.match(doc.getElementById("next-status").textContent, /1 条已过排期/);
    await fixture.click("#next-copy button"); assert.deepEqual(fixture.copied, [complete]);
    assert.equal(fixture.calls.filter(call => call.url === "/api/control").length, 0);
    assert.equal(fixture.calls.filter(call => call.url === "/api/posts?status=queued").length, 1);
    checks.push("next_actual_queued_post_uses_earliest_valid_future_due_and_keeps_safe_complete_text");
  }
  {
    for (const due_at of [null, "2026-10-13T01:43:00", "2026-11-31T01:43:00Z"]) {
      const fixture = browser({ queuedRows: [{ id: "bad-date", text: "不能冒充下一条", status: "queued", due_at }] }); await fixture.flush();
      assert.equal(fixture.document.getElementById("next-time").textContent, "未确认");
      assert.equal(fixture.document.getElementById("next-fulltext").textContent, "");
      assert.equal(fixture.document.getElementById("next-details").classList.contains("hidden"), true);
      assert.doesNotMatch(fixture.document.getElementById("next-time").textContent, /01:29|03:11|04:37/);
    }
    const past = browser({ queuedRows: [{ id: "old", text: "旧排期", status: "queued", due_at: "2026-10-13T01:00:00Z" }] }); await past.flush();
    assert.equal(past.document.getElementById("next-time").textContent, "待核验");
    assert.match(past.document.getElementById("next-status").textContent, /排期时间已过.*对账/);
    assert.equal(past.document.getElementById("next-fulltext").textContent, "");
    const empty = browser({ queuedRows: [] }); await empty.flush();
    assert.equal(empty.document.getElementById("next-time").textContent, "暂无未来排期");
    assert.equal(empty.document.getElementById("count-queued").textContent, "2");
    checks.push("missing_invalid_or_past_due_cannot_invent_next_post_from_random_plan_or_zero_counts");
  }
  {
    const fixture = browser({ queuedReadError: 503 }); await fixture.flush();
    assert.equal(fixture.document.getElementById("next-time").textContent, "未确认");
    assert.match(fixture.document.getElementById("next-status").textContent, /无法读取.*手动刷新/);
    assert.equal(fixture.document.getElementById("next-fulltext").textContent, "");
    assert.equal(fixture.document.getElementById("count-queued").textContent, "2");
    assert.equal(fixture.document.getElementById("pause").disabled, false);
    assert.doesNotMatch(fixture.document.body.textContent, /private queued read failure/);
    assert.equal(fixture.calls.filter(call => call.url === "/api/posts?status=queued").length, 1);
    checks.push("next_queue_read_failure_is_unknown_without_falsifying_counts_or_retrying");
  }
  {
    for (const status of [401, 403]) {
      const fixture = browser(); await fixture.flush();
      assert.notEqual(fixture.document.getElementById("next-fulltext").textContent, "");
      fixture.queuedError(status); await fixture.click('.nav[data-view="overview"]');
      for (const id of ["next-preview", "next-date", "next-fulltext", "next-links", "next-copy"]) assert.equal(fixture.document.getElementById(id).textContent, "");
      assert.equal(fixture.document.getElementById("next-details").classList.contains("hidden"), true);
      assert.equal(fixture.document.getElementById("identity").textContent, "");
      assert.equal(fixture.document.getElementById("production-app").classList.contains("hidden"), true);
      assert.equal(fixture.document.getElementById("pause").disabled, true);
      assert.equal(fixture.document.getElementById("resume").disabled, true);
    }
    checks.push("next_queue_auth_denial_clears_all_new_private_preview_fields");
  }
  {
    const row = text => [{ id: text, text, status: "queued", due_at: futureDue }];
    const fixture = browser({ holdQueuedNumber: 2, queuedSnapshots: [row("初次私有正文"), row("过期请求不能回填的正文"), row("重新登录后的最新正文")] });
    await fixture.flush(); assert.equal(fixture.document.getElementById("next-fulltext").textContent, "初次私有正文");
    await fixture.click('.nav[data-view="overview"]');
    fixture.postsError(401); await fixture.click('.nav[data-view="posts"]');
    assert.equal(fixture.document.getElementById("next-fulltext").textContent, "");
    fixture.rotate("new-owner-session"); await fixture.click("#auth-retry");
    await fixture.click('.nav[data-view="overview"]');
    assert.equal(fixture.document.getElementById("next-fulltext").textContent, "重新登录后的最新正文");
    fixture.releaseQueued(); await fixture.flush();
    assert.equal(fixture.document.getElementById("next-fulltext").textContent, "重新登录后的最新正文");
    assert.doesNotMatch(fixture.document.body.textContent, /过期请求不能回填/);
    checks.push("in_flight_old_next_preview_cannot_repopulate_after_denial_and_manual_reauthentication");
  }
  {
    const fixture = browser({ sending: 1, uncertain: 2 }); await fixture.flush();
    assert.equal(fixture.document.getElementById("count-uncertain").textContent, "3");
    assert.equal(fixture.document.getElementById("attention").classList.contains("hidden"), false);
    assert.match(fixture.document.getElementById("attention").textContent, /3 条提交需核对/);
    checks.push("uncertain_or_sending_attention_remains_prominent_on_compact_home");
  }
  {
    for (const [due_at, expected] of [["2026-10-13T02:43:00Z", "今天 10:43"], ["2026-10-14T02:43:00Z", "明天 10:43"], ["2026-10-15T00:43:00Z", "10/15 08:43"]]) {
      const fixture = browser({ queuedRows: [{ id: "future", text: "真实未来排期", status: "queued", due_at }] }); await fixture.flush();
      assert.equal(fixture.document.getElementById("next-time").textContent, expected);
      assert.equal(fixture.document.getElementById("next-heading").textContent, "下一条已排期");
      assert.doesNotMatch(fixture.document.getElementById("next-time").textContent, /:\d\d:\d\d/);
      assert.match(fixture.document.getElementById("next-date").textContent, /2026\/10\//);
    }
    checks.push("next_time_uses_shanghai_today_tomorrow_or_calendar_date_with_full_date_in_details");
  }
  {
    const fixture = browser({ deployment: { status: "rolled_back", stale: false,
      online_sha: 'a'.repeat(40), latest_sha: 'b'.repeat(40), rollback: 'succeeded',
      last_checked_at: now, last_error: 'post_health_failed' } });
    await fixture.flush(); await fixture.click('.nav[data-view="settings"]');
    assert.match(fixture.document.getElementById('deployment-summary').textContent, /回退/);
    assert.match(fixture.document.getElementById('deployment-details').textContent, /GitHub main.*bbbbbbbbbbbb.*服务器线上.*aaaaaaaaaaaa/s);
    assert.match(fixture.document.getElementById('deployment-details').textContent, /健康检查失败.*成功/s);
    assert.equal(fixture.calls.filter(c => c.request.method === 'POST').length, 0);
    fixture.postsError(401); await fixture.click('.nav[data-view="posts"]');
    assert.equal(fixture.document.getElementById('deployment-details').textContent, '');
    checks.push('deployment_versions_failures_and_rollback_visible_readonly_and_cleared_on_auth_expiry');
  }
  {
    const fixture = browser({ hash: "#runs" }); await fixture.flush();
    assert.equal(fixture.document.getElementById("breadcrumb").textContent,"运行记录");
    assert.ok(fixture.calls.some(c=>c.url==="/api/runs"));assert.ok(!fixture.calls.some(c=>c.url==="/api/posts?status=queued"));
    fixture.window.location.hash="#settings";fixture.window.dispatchEvent(new fixture.window.Event("hashchange"));await fixture.flush();
    assert.equal(fixture.document.getElementById("breadcrumb").textContent,"设置");
    fixture.window.location.hash="#https://untrusted.invalid";fixture.window.dispatchEvent(new fixture.window.Event("hashchange"));await fixture.flush();
    assert.equal(fixture.document.getElementById("breadcrumb").textContent,"设置");checks.push("cross_page_routes_are_whitelisted_and_load_only_requested_section");
  }
  {
    const fixture = browser({ holdJSON:"/api/overview", manualTimers:true });await fixture.flush();
    assert.equal(fixture.document.getElementById("refresh").disabled,true);fixture.expire();await fixture.flush();
    assert.equal(fixture.document.getElementById("refresh").disabled,false);assert.equal(fixture.document.getElementById("pause").disabled,true);assert.equal(fixture.pendingTimers(),0);
    assert.equal(fixture.calls.filter(c=>c.url==="/api/overview").length,1);
    await fixture.click("#refresh");assert.equal(fixture.document.getElementById("pause").disabled,false);assert.equal(fixture.pendingTimers(),0);checks.push("overview_timeout_includes_body_decode_and_explicit_refresh_recovers_without_retry");
  }
  {
    const fixture = browser();await fixture.flush();const before=fixture.calls.length;
    fixture.window.dispatchEvent(new fixture.window.Event("offline"));assert.equal(fixture.document.getElementById("pause").disabled,true);assert.equal(fixture.calls.length,before);
    assert.match(fixture.document.getElementById("connection-state").textContent,/需要刷新/);await fixture.click("#pause");assert.equal(fixture.calls.filter(c=>c.url==="/api/control").length,0);
    await fixture.click("#refresh");assert.equal(fixture.document.getElementById("pause").disabled,false);checks.push("network_change_marks_old_control_stale_without_automatic_reads_or_writes");
  }
  {
    const row=text=>[{id:text,topic:text,text,status:"ready",quality_score:91,generated_at:now,expires_at:now}];
    const fixture=browser({holdPostNumber:1,postSnapshots:[row("OLD_RESULT"),row("NEW_RESULT")]});await fixture.flush();
    await fixture.click('.nav[data-view="posts"]');await fixture.click('.nav[data-view="posts"]');assert.match(fixture.document.getElementById("posts").textContent,/NEW_RESULT/);
    fixture.releasePost();await fixture.flush();assert.match(fixture.document.getElementById("posts").textContent,/NEW_RESULT/);assert.doesNotMatch(fixture.document.getElementById("posts").textContent,/OLD_RESULT/);checks.push("slow_older_post_response_cannot_replace_newer_read");
  }
  {
    const fixture=browser({holdJSON:"/api/control",manualTimers:true});await fixture.flush();await fixture.click("#pause");fixture.expire();await fixture.flush();
    assert.equal(fixture.calls.filter(c=>c.url==="/api/control").length,1);assert.match(fixture.document.getElementById("notice").textContent,/结果尚未确认/);assert.equal(fixture.document.getElementById("pause").disabled,true);
    await fixture.click("#refresh");assert.match(fixture.document.getElementById("control-title").textContent,/已暂停/);assert.equal(fixture.calls.filter(c=>c.url==="/api/control").length,1);checks.push("write_body_timeout_requires_state_reconciliation_and_never_reposts");
  }

  {
    const row=(id,text,views,velocity)=>({id,text,url:'https://x.com/i/web/status/'+id,author_handle:'fixture',created_at:now,context_complete:true,metrics:{views,reposts:2,replies:4,likes:8,quotes:null},velocity_per_hour:velocity});
    const f=browser({trends:{result:{status:'sampled',scope:'跨话题公开样本',observed_at:now,records:[row('100','电影放映规则的公开讨论 <img src=x onerror=alert(1)>',1000,null),row('101','游戏赛事的公开公告与赛程',3000,2),row('102','生活消费的另一条完整原帖',null,null)]}}});
    await f.flush();await f.click('.nav[data-view="trends"]');const doc=f.document;
    assert.equal(doc.querySelectorAll('.hotspot-card').length,3);assert.match(doc.querySelector('.hotspot-card').textContent,/游戏/);
    assert.match(doc.querySelector('.hotspot-summary').textContent,/4,000/);assert.match(doc.querySelector('.hotspot-summary').textContent,/2\/3/);
    assert.equal(doc.querySelector('#trends img'),null);assert.equal(doc.querySelectorAll('#trends button').length,0);
    const before=f.calls.length;doc.querySelector('#hotspot-category option[value="娱乐文化"]').selected=true;
    doc.getElementById('hotspot-category').dispatchEvent(new f.window.Event('change'));assert.equal(doc.querySelectorAll('.hotspot-card').length,1);
    assert.match(doc.querySelector('.hotspot-card').textContent,/增速待观察/);assert.equal(f.calls.length,before);
    f.denyNext(401);await f.click('#refresh');assert.equal(doc.getElementById('trends').textContent,'');
    checks.push('wide_hotspots_sort_filter_missing_metrics_and_auth_clear_without_new_reads_or_writes');
  }
  {
    const posts = [
      { id: "project-quote", topic: "项目资料演示", text: "一个有明确用途的项目。\nhttps://example.com/project", status: "ready", quality_score: 90,
        presentation: { content_type: "project_intro", intent: "native_quote", delivery: "not_submitted", attachment_count: 0,
          selection_reason: "native_quote_preferred", project: { status: "documented", sources: [{ name: '<img src=x onerror="alert(1)">', url: "https://example.com/project",
            release_status: "preview", relationship: "none_declared", observed_at: now, capability_quote: "可以导出本地文件。", limitation_quote: "预览版不支持协作。" }] } } },
      { id: "project-image", topic: "自有截图演示", text: "项目的一个具体使用门槛。", status: "ready", quality_score: 92,
        media: [{ type: "image", url: "https://cdn.example.org/owned.png", source_url: "https://example.com/project" }],
        presentation: { content_type: "project_intro", intent: "image", delivery: "not_submitted", rights_status: "owned", selection_reason: "authorized_attachment", project: { status: "not_recorded" } } },
      { id: "old", topic: "历史未分类", text: "保留历史实际记录。", status: "ready", quality_score: 91 },
    ];
    const fixture = browser({ postSnapshots: [posts] }); await fixture.flush(); await fixture.click('.nav[data-view="posts"]');
    const doc = fixture.document, before = fixture.calls.length;
    assert.equal(doc.querySelectorAll("#posts .post-card").length, 3);
    assert.match(doc.querySelector("#posts .post-classification").textContent, /内容 · 项目介绍.*拟用形式 · 原生引用卡/);
    assert.match(doc.getElementById("posts").textContent, /引用卡不计作独立附图/);
    assert.match(doc.getElementById("posts").textContent, /登记依据：本人自有/);
    assert.match(doc.getElementById("posts").textContent, /预览.*资料由运营者登记.*不代表本账号亲自使用/s);
    assert.equal(doc.querySelectorAll("#posts img,#posts video,#posts iframe").length, 0);
    doc.querySelector('#post-form-filter option[value="image"]').selected = true;
    doc.getElementById("post-form-filter").dispatchEvent(new fixture.window.Event("change"));
    assert.equal(doc.querySelectorAll("#posts .post-card").length, 1);
    assert.match(doc.getElementById("posts").textContent, /自有截图演示/);
    assert.match(doc.getElementById("posts-summary").textContent, /读取 3 条.*显示 1 条/);
    assert.equal(fixture.calls.length, before);
    const template = doc.querySelector('a[href="/owned-media-template.json"]');
    assert.equal(template.getAttribute("download"), "素材登记-待填写.json");
    assert.match(doc.querySelector(".asset-guide").textContent, /不会上传文件或自动修改生产配置/);
    fixture.denyNext(401); await fixture.click("#refresh");
    assert.equal(doc.getElementById("post-filters").textContent, "");
    assert.equal(doc.getElementById("posts").textContent, "");
    checks.push("category_form_project_attribution_filters_and_media_preview_are_local_safe_and_clear_on_logout");
  }
  {
    const fixture = browser({ runs: [{ status: "complete", started_at: now, finished_at: now,
      stats: { generated: 0, project_supply: { eligible_candidates: 5, rank_input: 4, selected: 0, rejection_counts: { project_evidence_expired: 2 } } } }] });
    await fixture.flush(); await fixture.click('.nav[data-view="runs"]');
    const detail = fixture.document.querySelector(".project-run").textContent;
    assert.match(detail, /可进入选题 5.*送入评分 4.*评分返回 未知.*通过门槛 未知.*本轮入选 0/);
    assert.match(detail, /资料过期 2/);
    assert.equal(fixture.calls.filter(call => call.request.method === "POST").length, 0);
    checks.push("project_supply_stages_distinguish_missing_from_zero_without_claiming_drafts_or_adding_calls");
  }
  {
    const fixture = browser({ hash: "#runs", runs: [{ status: "complete", started_at: now, finished_at: now,
      stats: { generated: 0, writing_version: "zh-evidence-led-variety-6", generation_stage: "persist", editorial_outcome: "audit_rejected",
        drafts_returned: 2, drafts_accepted: 2, reviews_returned: 2, audit_approved: 0, resumed_content_stage: "drafted",
        audit_rejection_reasons: { style_generic_stance_tail: 1, unsupported_facts: 1, "private review prose": 2 },
        writing_structure: { version: 2, sample_count: 12, report_then_stance_count: 9, paragraph_counts: { 2: 9, private: 1 } } } }] });
    await fixture.flush();
    const detail = fixture.document.querySelector(".generation-diagnostics").textContent;
    assert.match(detail, /本轮生成规则：v6.*进行阶段：保存审核结果/);
    assert.match(detail, /审核通过 0/); assert.match(detail, /事实证据不足 1/); assert.match(detail, /风格：空泛态度尾句 1/);
    assert.match(detail, /从已保存草稿恢复/); assert.match(detail, /样本 12.*介绍后态度线索 9.*含细节线索 未知/);
    assert.match(detail, /2段 9/); assert.match(detail, /不表示已有备选或排期已被改写/);
    assert.doesNotMatch(detail, /private/);
    assert.equal(fixture.calls.filter(call => call.request.method === "POST").length, 0);
    checks.push("style_and_fact_rejections_are_distinct_with_versioned_bounded_history_and_no_queue_rewrite_claim");
  }
  {
    const fixture = browser({ hash: "#runs", runs: [
      { status: "complete", started_at: now, stats: { generated: 0, editorial_outcome: "no_fresh_candidates", generation_stage: "collect" } },
      { status: "complete", started_at: now, stats: { generated: 0, editorial_outcome: "draft_checks_rejected", generation_stage: "draft_check", draft_rejection_reasons: { invalid_source_or_quote: 1 } } },
      { status: "complete", started_at: now, stats: { generated: 0, editorial_outcome: "ai_budget_limited", ai_budget_limited: true, writing_version: "zh-evidence-led-variety-5" } },
      { status: "complete", started_at: now, stats: { generated: 0, writing_structure: { version: 2, sample_count: 0 } } },
    ] });
    await fixture.flush();
    const details = [...fixture.document.querySelectorAll(".generation-diagnostics")].map(element => element.textContent);
    assert.match(details[0], /没有合格新素材/);
    assert.match(details[1], /草稿未通过本地检查.*来源或摘录不匹配 1/);
    assert.match(details[2], /本轮生成规则：v5.*生成受预算或冷却限制/);
    assert.match(details[3], /本轮生成规则：未记录.*审核通过 未知.*近期结构统计 v2：样本 0/);
    assert.doesNotMatch(details[3], /本轮生成规则：v6|审核通过 0/);
    checks.push("no_source_local_check_and_budget_gates_are_distinct_and_missing_writer_or_counts_stay_unknown");
  }
  {
    const fixture = browser({ queuedRows: [{ id: "uncertain-media", topic: "附件回执缺失", text: "已排期的正文", status: "queued", due_at: futureDue,
      presentation: { content_type: "hot_take", intent: "image", delivery: "unknown", rights_status: "permission", project: { status: "not_recorded" } } }] });
    await fixture.flush(); await fixture.click('.nav[data-view="posts"]'); await fixture.click('.tab[data-status="queued"]');
    assert.match(fixture.document.getElementById("posts").textContent, /媒体结果未记录/);
    assert.doesNotMatch(fixture.document.getElementById("posts").textContent, /图片已发布|Buffer 已受理附件/);
    checks.push("queued_attachment_intent_without_receipt_never_claims_publication_success");
  }
  {
    const fixture = browser({ postSnapshots: [[{ id: "ready-conflict", topic: "投影已拒绝冲突回执", text: "审核后的备选正文", status: "ready",
      media: [{ type: "image", url: "https://cdn.example.org/owned.png", source_url: "https://example.com/project" }],
      media_delivery: { status: "attached" },
      presentation: { content_type: "project_intro", intent: "image", delivery: "not_submitted", rights_status: "owned", project: { status: "not_recorded" } } },
    { id: "quote-conflict", topic: "引用卡冲突回执", text: "引用评论正文", status: "ready", media_delivery: { status: "text_fallback" },
      presentation: { content_type: "hot_take", intent: "native_quote", delivery: "not_submitted", project: { status: "not_recorded" } } }]] });
    await fixture.flush(); await fixture.click('.nav[data-view="posts"]');
    const shown = fixture.document.getElementById("posts").textContent;
    assert.doesNotMatch(shown, /已受理附件|表示发布接口受理|素材未能附上|仅正文与来源链接/);
    assert.match(shown, /待附加/); assert.match(shown, /引用卡不计作独立附图/);
    checks.push("client_honors_safe_projection_and_never_reinterprets_conflicting_raw_media_receipts");
  }
  console.log(JSON.stringify({ passed: checks.length, checks }, null, 2));
})().catch((error) => { console.error(error); process.exitCode = 1; });
