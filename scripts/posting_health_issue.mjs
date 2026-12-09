// Synchronize a single monitoring Issue without copying any raw production data.
import { readFileSync } from "node:fs";
import { join } from "node:path";

const REPO = "lesanderst2of-hash/x-";
const TITLE = "[X 自动巡检] 发帖链路异常";
const MARK = "<!-- x-autoposter-health:v1 -->";
const COMPONENTS = Object.freeze({
  configuration_invalid: "生产配置", runtime_disabled: "发帖开关",
  database_url_missing: "数据库凭据", database_unavailable: "数据库访问",
  schema_outdated: "数据库版本", operator_paused: "人工暂停",
  worker_missing: "发帖任务缺失", worker_overdue: "定时任务逾期",
  worker_stuck: "任务卡住", worker_failed: "发帖任务失败",
  generation_deferred: "AI 生成失败", ai_budget_limited: "AI 预算/限流",
  ai_reservation_unknown: "AI 费用预留", source_all_unavailable: "全部素材来源",
  source_partial_unavailable: "部分素材来源", x_sampler_disabled: "X 采集门控",
  x_sampler_missing: "X 采集缺失", x_sampler_failed: "X 采集失败",
  x_sampler_stale: "X 采集过期", delivery_uncertain: "投递结果未知",
  delivery_failed: "Buffer 失败", queue_reconciliation_late: "排期未对账",
  inventory_empty_18h: "长期无新帖", buffer_probe_credentials_missing: "Buffer 读取凭据",
  buffer_auth_rejected: "Buffer 授权", buffer_probe_rate_limited: "Buffer 限流",
  buffer_probe_unavailable: "Buffer 读取失败", buffer_identity_mismatch: "Buffer 频道异常",
  buffer_channel_paused: "Buffer 队列暂停", buffer_channel_disconnected: "Buffer 频道断开",
  buffer_timezone_mismatch: "Buffer 时区异常", monitor_report_missing: "巡检自检失败",
  run_diagnostics_invalid: "任务诊断格式", worker_capacity_limited: "Buffer 容量",
  x_snapshot_unusable: "X 快照状态",
});

export function validateDiagnosis(report, { expectedRunId = null, now = Date.now() } = {}) {
  try {
    if (report?.version !== 1 || !["ok", "warning", "critical"].includes(report.status) ||
        !Array.isArray(report.checks) || report.checks.length > 64) throw Error();
    if (typeof report.observed_at_utc !== "string" ||
        !/(?:Z|[+-]\d\d:\d\d)$/.test(report.observed_at_utc)) throw Error();
    const observed = Date.parse(report.observed_at_utc);
    if (!Number.isFinite(observed) || observed > now + 300000 ||
        now - observed > 7200000) throw Error();
    if (expectedRunId !== null && report.run_id !== expectedRunId) throw Error();
    const codes = [...new Set(report.checks.map((x) => x?.code))].sort();
    if (codes.some((code) => !Object.hasOwn(COMPONENTS, code)) ||
        (report.status === "ok") !== (codes.length === 0)) throw Error();
    // A stale or partial report must never close an open incident.
    if (report.status === "ok" && report.metrics?.checks_complete !== true) throw Error();
    return {
      status: report.status, codes,
      ...(report.metrics?.checks_complete === true &&
          report.metrics?.buffer_probe === "verified_readonly" ? { bufferVerified: true } : {}),
    };
  } catch {
    return { status: "critical", codes: ["monitor_report_missing"] };
  }
}
export function loadDiagnosis(path, options = {}) {
  try {
    const data = readFileSync(path);
    if (data.length === 0 || data.length > 65536) throw Error();
    return validateDiagnosis(JSON.parse(data.toString("utf8")), options);
  } catch {
    return validateDiagnosis(null);
  }
}
export function issueBody(diagnosis, runId) {
  const codes = diagnosis.codes;
  return [
    MARK,
    "<!-- codes:" + codes.join(",") + " -->",
    "# X 发帖链路告警",
    "",
    "**等级：** " + (diagnosis.status === "critical" ? "严重" :
      diagnosis.status === "warning" ? "警告" : "已恢复（可核查范围）"),
    "",
    "| 故障位置 | 代码 |", "| --- | --- |",
    ...codes.map((code) => "| " + COMPONENTS[code] + " | " + code + " |"),
    "",
    "[查看巡检任务、诊断信息和修复建议](https://github.com/" +
      REPO + "/actions/runs/" + runId + ")",
    "",
    "告警仅记录固定代码，不读写发帖、发布队列或数据库；",
    "Buffer 已发记录不等于 X 页面可见验证。",
    ...(diagnosis.bufferRecheckPending ? ["已有 Buffer 告警尚未重新核查，保留上次异常结论。"] : []),
    "同一故障不会每小时重复开 Issue，恢复后自动关闭。",
  ].join("\n");
}
async function api(path, method = "GET", body = undefined) {
  const response = await fetch("https://api.github.com" + path, {
    method, redirect: "error", signal: AbortSignal.timeout(15000),
    headers: {
      Authorization: "Bearer " + process.env.GITHUB_TOKEN,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "XAutoposter-Health-Monitor",
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  if (!response.ok) throw Error("Issues API HTTP " + response.status);
  return response.json();
}
// A skipped / rate-limited Buffer probe cannot prove a previous channel
// incident has recovered. Hold the last fixed Buffer codes until a new
// verified channel observation explicitly clears them.
const SEVERE_BUFFER_CODES = new Set([
  "buffer_auth_rejected", "buffer_identity_mismatch", "buffer_channel_paused",
  "buffer_channel_disconnected", "buffer_timezone_mismatch",
]);
function priorBufferCodes(issue) {
  const match = issue?.body?.match(/<!-- codes:([a-z0-9_,]*) -->/);
  return match ? [...new Set(match[1].split(",").filter(
    (code) => code.startsWith("buffer_") && Object.hasOwn(COMPONENTS, code)
  ))] : [];
}
export async function syncIssue(diagnosis, { call = api, runId = process.env.GITHUB_RUN_ID } = {}) {
  const path = "/repos/" + REPO + "/issues";
  let issue = null;
  for (let page = 1; page <= 5; page++) {
    const rows = await call(path + "?state=open&per_page=100&page=" + page);
    if (!Array.isArray(rows)) throw Error("Issues list invalid");
    issue = rows.find((x) => !x.pull_request && x.title === TITLE &&
      x.user?.login === "github-actions[bot]" && x.user?.type === "Bot" &&
      typeof x.body === "string" && x.body.includes(MARK));
    if (issue || rows.length < 100) break;
    if (page === 5) throw Error("Too many open issues");
  }
  let effective = diagnosis;
  if (issue && diagnosis.bufferVerified !== true) {
    const previous = priorBufferCodes(issue);
    if (previous.length) {
      const codes = [...new Set([...diagnosis.codes, ...previous])].sort();
      const status = diagnosis.status === "critical" ||
        previous.some((code) => SEVERE_BUFFER_CODES.has(code))
        ? "critical" : "warning";
      effective = { ...diagnosis, codes, status, bufferRecheckPending: true };
    }
  }
  if (!effective.codes.length) {
    if (issue) await call(path + "/" + issue.number, "PATCH", {
      state: "closed", state_reason: "completed",
      body: issueBody({ status: "ok", codes: [] }, runId),
    });
    return issue ? "closed" : "healthy";
  }
  const fingerprint = "<!-- codes:" + effective.codes.join(",") + " -->";
  if (issue?.body?.includes(fingerprint)) return "unchanged";
  const body = issueBody(effective, runId);
  if (issue) {
    await call(path + "/" + issue.number, "PATCH", { body });
    // An Issue body edit may not notify watchers; one comment when the
    // fingerprint changes provides a notification without hourly duplicates.
    await call(path + "/" + issue.number + "/comments", "POST", { body });
    return "updated";
  }
  const created = await call(path, "POST", { title: TITLE, body });
  if (!Number.isSafeInteger(created.number)) throw Error("Creation unconfirmed");
  return "created";
}
async function main() {
  if (process.env.GITHUB_REPOSITORY !== REPO ||
      process.env.GITHUB_REF !== "refs/heads/main" ||
      !["schedule", "workflow_dispatch"].includes(process.env.GITHUB_EVENT_NAME) ||
      !/^[0-9]+$/.test(process.env.GITHUB_RUN_ID || "") ||
      !process.env.GITHUB_TOKEN) throw Error("Invalid GitHub context");
  const report = loadDiagnosis(join(process.env.RUNNER_TEMP, "posting-health-report.json"),
    { expectedRunId: process.env.GITHUB_RUN_ID });
  process.stdout.write("health_issue_" + await syncIssue(report) + "\n");
}
if (process.argv[1]?.endsWith("/posting_health_issue.mjs")) {
  main().catch(() => {
    process.stderr.write("health_issue_sync_failed; inspect Actions and issues permission\n");
    process.exitCode = 1;
  });
}
