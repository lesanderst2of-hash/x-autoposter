import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { issueBody, loadDiagnosis, syncIssue, validateDiagnosis } from "./posting_health_issue.mjs";

const healthy = { version: 1, status: "ok", checks: [],
  observed_at_utc: new Date().toISOString(), metrics: { checks_complete: true } };
const fault = { version: 1, status: "critical",
  observed_at_utc: new Date().toISOString(), metrics: { checks_complete: true }, checks: [
  { code: "generation_deferred", message: "UNTRUSTED_TOKEN_should_not_leak" },
] };
const path = "/repos/lesanderst2of-hash/x-/issues";

test("only fixed known fault codes can appear in GitHub issue text", () => {
  const value = validateDiagnosis(fault);
  assert.deepEqual(value, { status: "critical", codes: ["generation_deferred"] });
  const body = issueBody(value, "98765");
  assert.match(body, /generation_deferred/);
  assert.match(body, /actions\/runs\/98765/);
  assert.doesNotMatch(body, /UNTRUSTED_TOKEN/);
  assert.deepEqual(validateDiagnosis({ ...fault, checks: [{ code: "credential-leak-xyz" }] }),
                   { status: "critical", codes: ["monitor_report_missing"] });
  assert.deepEqual(validateDiagnosis({ ...fault, status: "ok" }),
                   { status: "critical", codes: ["monitor_report_missing"] });
});

test("missing and invalid oversized report are self-monitoring failures", () => {
  const dir = mkdtempSync(join(tmpdir(), "x-health-"));
  try {
    assert.deepEqual(loadDiagnosis(join(dir, "absent.json")).codes,
                     ["monitor_report_missing"]);
    writeFileSync(join(dir, "health.json"), "BAD_JSON");
    assert.deepEqual(loadDiagnosis(join(dir, "health.json")).codes,
                     ["monitor_report_missing"]);
    writeFileSync(join(dir, "health.json"), JSON.stringify(healthy));
    assert.deepEqual(loadDiagnosis(join(dir, "health.json")).codes, []);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test("same codes create only one Issue, changes update it, full recovery closes it", async () => {
  let active = [];
  let writes = 0;
  const call = async (route, method = "GET", body = null) => {
    if (method === "GET") {
      assert.equal(route, path + "?state=open&per_page=100&page=1");
      return active.map((item) => ({ ...item }));
    }
    writes++;
    assert.equal(body?.title === undefined || body.title.includes("X 自动巡检"), true);
    if (method === "POST" && route.endsWith("/comments")) {
      assert.equal(route, path + "/99/comments");
      return {};
    }
    if (method === "POST") {
      assert.equal(route, path);
      const issue = { number: 99, title: body.title, body: body.body,
        user: { login: "github-actions[bot]", type: "Bot" } };
      active = [issue];
      return issue;
    }
    assert.equal(route, path + "/99");
    if (body.state === "closed") {
      assert.equal(body.state_reason, "completed");
      active = [];
    } else {
      active[0].body = body.body;
    }
    return {};
  };
  const opts = { call, runId: "98765" };
  assert.equal(await syncIssue(validateDiagnosis(fault), opts), "created");
  assert.equal(writes, 1);
  assert.equal(await syncIssue(validateDiagnosis(fault), opts), "unchanged");
  assert.equal(writes, 1);
  assert.equal(await syncIssue(validateDiagnosis({
    ...fault, checks: [{ code: "worker_overdue" }],
  }), opts), "updated");
  assert.equal(writes, 3);
  assert.equal(await syncIssue(validateDiagnosis(healthy), opts), "closed");
  assert.equal(writes, 4);
  assert.equal(await syncIssue(validateDiagnosis(healthy), opts), "healthy");
  assert.equal(writes, 4);
});

test("stale or partial green reports cannot close a prior incident", () => {
  const partial = validateDiagnosis({ ...healthy, metrics: { checks_complete: false } });
  assert.deepEqual(partial.codes, ["monitor_report_missing"]);
  const stale = validateDiagnosis({ ...healthy, observed_at_utc: "2020-01-01T00:00:00Z" });
  assert.deepEqual(stale.codes, ["monitor_report_missing"]);
  const wrongRun = validateDiagnosis({ ...healthy, run_id: "123" },
    { expectedRunId: "456" });
  assert.deepEqual(wrongRun.codes, ["monitor_report_missing"]);
});

test("a skipped Buffer recheck cannot clear a previously confirmed channel failure", async () => {
  let active = [], actions = [];
  const call = async (route, method = "GET", body = null) => {
    if (method === "GET") return active.map((item) => ({ ...item }));
    actions.push({ route, method, body });
    if (method === "POST" && route.endsWith("/comments")) return { id: 1 };
    if (method === "POST") {
      const created = { number: 82, title: body.title, body: body.body,
        user: { login: "github-actions[bot]", type: "Bot" } };
      active = [created];
      return created;
    }
    if (body.state === "closed") active = [];
    else active[0].body = body.body;
    return {};
  };
  const opts = { call, runId: "98765" };
  const failed = { status: "critical", codes: ["buffer_channel_paused"], bufferVerified: true };
  assert.equal(await syncIssue(failed, opts), "created");
  assert.equal(actions.length, 1);
  assert.equal(await syncIssue(validateDiagnosis(healthy), opts), "unchanged");
  assert.equal(actions.length, 1, "unverified green status must not close Buffer alert");
  const aiWarning = { status: "warning", codes: ["ai_reservation_unknown"] };
  assert.equal(await syncIssue(aiWarning, opts), "updated");
  assert.match(active[0].body, /buffer_channel_paused/);
  assert.match(active[0].body, /ai_reservation_unknown/);
  assert.match(active[0].body, /尚未重新核查/);
  assert.equal(await syncIssue(aiWarning, opts), "unchanged");
  const rechecked = { ...aiWarning, bufferVerified: true };
  assert.equal(await syncIssue(rechecked, opts), "updated");
  assert.doesNotMatch(active[0].body, /buffer_channel_paused/);
  const goodReport = { ...healthy, metrics: { ...healthy.metrics, buffer_probe: "verified_readonly" } };
  const verified = validateDiagnosis(goodReport);
  assert.equal(verified.bufferVerified, true);
  assert.equal(await syncIssue(verified, opts), "closed");
  assert.equal(active.length, 0);
});

test("Issue read failure refuses to create another uncertain duplicate", async () => {
  const fail = async () => { throw Error("unsure whether created"); };
  await assert.rejects(syncIssue(validateDiagnosis(fault), { call: fail, runId: "123" }));
});

test("only the expected fixed repository is used for sync; no third-party URLs", async () => {
  const called = [];
  const call = async (route, method = "GET", body = null) => {
    called.push({ route, method, body });
    if (method === "GET") return [];
    return { number: 5 };
  };
  await syncIssue(validateDiagnosis(fault), { call, runId: "777" });
  assert.ok(called.every((item) => item.route.startsWith(path)));
  assert.equal(called.filter((item) => item.method === "POST").length, 1);
});
