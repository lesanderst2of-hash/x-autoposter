import test from "node:test";
import assert from "node:assert/strict";
import { deploymentConfig } from "../scripts/configure-deploy.mjs";

const env = { hyperdrive_id: "a".repeat(32), cache_disabled: "true", team_domain: "https://fixture.cloudflareaccess.com",
  policy_aud: "fixtureapplicationaudience0123456", console_origin: "https://x-autoposter-console.fixture.workers.dev" };
const settings = { schedule: { mode: "random_daily", timezone: "Asia/Shanghai", daily_target: 10,
  minimum_gap_minutes: 45, random_seed: "a".repeat(64) }, private: "unused-private-field" };

test("deployment binds only verified fixed account and owner with authenticated asset routing", async () => {
  const config = await deploymentConfig(env, settings);
  assert.equal(config.account_id, "44ac2478ce27cab51a0ca088c4032d87");
  assert.equal(config.vars.OWNER_EMAIL, "you@example.com");
  assert.equal(config.assets.run_worker_first, true);
  assert.equal(config.main, "console-worker.mjs");
  assert.equal(config.preview_urls, false);
  assert.equal(config.vars.HYPERDRIVE_CACHE_DISABLED, "true");
  assert.equal(config.hyperdrive[0].id, env.hyperdrive_id);
  assert.deepEqual(JSON.parse(config.vars.TRACKING_DISPLAY_JSON), { enabled: false });
  assert.deepEqual(JSON.parse(config.vars.SCHEDULE_JSON), settings.schedule);
  assert(!JSON.stringify(config).includes("unused-private-field"));
});
test("unverified cache, different host, team, audience, or missing provisioning cannot configure deployment", async () => {
  for (const patch of [{ cache_disabled: "false" }, { hyperdrive_id: "bad" }, { console_origin: "https://evil.test" },
    { console_origin: "https://x-autoposter-console.fixture.workers.dev/path" }, { team_domain: "https://evil.test" },
    { policy_aud: "bad" }, { team_domain: "" }]) {
    await assert.rejects(deploymentConfig({ ...env, ...patch }, settings), /PROVISIONING_OUTPUT_INVALID/);
  }
});
test("unexpected production schedule fails instead of silently displaying a different plan", async () => {
  for (const patch of [{ daily_target: 15 }, { timezone: "UTC" }, { minimum_gap_minutes: 10 },
    { random_seed: "invalid" }, { mode: "fixed" }]) {
    await assert.rejects(deploymentConfig(env, { schedule: { ...settings.schedule, ...patch } }), /PRODUCTION_SCHEDULE_INVALID/);
  }
});

test("reviewed repository schedule passes preparation without changing the posting plan", async () => {
  const {readFile}=await import('node:fs/promises');
  const actual=JSON.parse(await readFile(new URL('../../config/settings.json',import.meta.url),'utf8'));
  const before=JSON.stringify(actual);
  const config=await deploymentConfig(env,actual);
  assert.equal(config.vars.SCHEDULE_JSON,JSON.stringify({mode:actual.schedule.mode,
    timezone:actual.schedule.timezone,daily_target:10,minimum_gap_minutes:45,
    random_seed:actual.schedule.random_seed}));
  assert.equal(JSON.stringify(actual),before);
});

test("the posting console workflow propagates the same non-secret display binding", async () => {
  const {readFile}=await import('node:fs/promises');
  for(const name of ['console.yml']){
    const source=await readFile(new URL('../../.github/workflows/'+name,import.meta.url),'utf8');
    assert.match(source,/TRACKING_DISPLAY_JSON: \$\{\{ vars\.TRACKING_DISPLAY_JSON \}\}/);
    assert.match(source,/group: x-autoposter-console-deploy/);
    assert.match(source,/cancel-in-progress: false/);
  }
});
