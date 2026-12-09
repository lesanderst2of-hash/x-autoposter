/* Cryptographic verification and mocked SQL transactions; never a real database. */
import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { accessVerifier, createWorker, sanitizeTrends } from "../worker.mjs";
import { createConsole } from "../console-worker.mjs";

const NOW = Date.parse("2026-10-13T03:22:17Z");
const PAIR = await crypto.subtle.generateKey({ name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" }, true, ["sign", "verify"]);
const PUBLIC = { ...await crypto.subtle.exportKey("jwk", PAIR.publicKey), kid: "fixture-key", alg: "RS256", use: "sig" };
const base = { TEAM_DOMAIN: "https://fixture.cloudflareaccess.com", OWNER_EMAIL: "owner@example.org", POLICY_AUD: "fixtureapplicationaudience0123456",
  CONSOLE_ORIGIN: "https://console.example.org", HYPERDRIVE_CACHE_DISABLED: "true", HYPERDRIVE: { connectionString: "postgres://fixture:unissued@database.invalid/test" } };
const encode = value => Buffer.from(typeof value === "string" ? value : JSON.stringify(value)).toString("base64url");
async function token(overrides = {}, header = {}) {
  const claims = { iss: base.TEAM_DOMAIN, aud: [base.POLICY_AUD], email: base.OWNER_EMAIL, type: "app", iat: NOW / 1000 - 30, exp: NOW / 1000 + 600, ...overrides };
  const input = encode({ alg: "RS256", kid: "fixture-key", ...header }) + "." + encode(claims);
  return input + "." + Buffer.from(await crypto.subtle.sign("RSASSA-PKCS1-v1_5", PAIR.privateKey, new TextEncoder().encode(input))).toString("base64url");
}
function setup(options = {}) {
  const calls = [], queries = [], transactions = [], reports = [], databaseReports = [], connections = [], lifecycle = [], state = { paused: 1, reason: "Fixture owner paused",
    updated_at: Object.hasOwn(options, "updatedAt") ? options.updatedAt : "2026-10-12T00:00:00+00:00" };
  let closed = 0, databaseWrite = false, connectionAttempts = 0;
  const failDatabase = stage => {
    const failure = options.dbFailures ? options.dbFailures[connectionAttempts - 1] : options.dbFailure;
    if (failure?.stage === stage) throw failure.error;
  };
  const sql = async (strings, ...values) => {
    const query = strings.join("?").replace(/\s+/g, " ").trim(); queries.push({ query, values });
    failDatabase(query.startsWith("SET LOCAL") ? "settings" : databaseWrite ? "write" : "read");
    if (query.startsWith("SET LOCAL")) return [];
    if (query.includes("pg_try_advisory_xact_lock")) return [{ acquired: options.lock !== false }];
    if (query.includes("AS unresolved")) return [{ unresolved: options.unresolved ?? 0 }];
    if (query.startsWith("UPDATE control")) { state.paused = values[0]; state.reason = values[1]; state.updated_at = values[2]; return [state]; }
    if (query.startsWith("INSERT INTO events")) return [];
    if (query.includes("event_type='deployment_status'")) return options.deployment || [];
    if (query.includes("FROM control")) return [{ ...state }];
    if (query.includes("GROUP BY status")) return [{ status: "ready", count: 2 }, { status: "queued", count: 1 }];
    if (query.includes("FROM api_usage")) return [{ calls: 4, effective_usd: 0.04, input_tokens: 100, output_tokens: 20, unconfirmed: 1 }];
    if (query.includes("FROM posts p JOIN topics")) return options.posts || [{ id: "fixture-post", topic: "原帖话题", text: '<img src=x onerror="bad">原帖评论。https://x.com/fixture/status/123', status: values[0], quality_score: 92, value_score: 90,
      generated_at: "2026-10-13T00:00:00+00:00", evidence_json: "unapproved/private", error: "postgres://secret" }];
    if (query.includes("FROM runs")) return options.runs || [{ id: "run-fixture", status: "completed", started_at: "2026-10-13T00:00:00+00:00", stats_json: JSON.stringify({ generated: 1, token: "sk-privatekey123456789", draft: "unapproved body", x_trends: {} }) }];
    throw new Error("Unexpected fixture SQL");
  };
  const connection = {
    begin: async (mode, fn) => { lifecycle.push("begin:" + connectionAttempts); databaseWrite = mode === "read write"; transactions.push({ mode, result: "started" }); try { failDatabase("begin"); const result = await fn(sql); transactions.at(-1).result = "committed"; return result; } catch (e) { transactions.at(-1).result = "rolled_back"; throw e; } },
    end: async () => { lifecycle.push("end:" + connectionAttempts); closed++; failDatabase("end"); if (options.dbEndError) throw options.dbEndError; },
  };
  const worker = createWorker({ clock: () => options.now ?? NOW, fetcher: async (url, init) => {
    calls.push({ type: "jwks", url, init }); return Response.json({ keys: [PUBLIC] });
  }, connect: async () => { connectionAttempts++; lifecycle.push("connect:" + connectionAttempts); calls.push({ type: "database" }); failDatabase("connect"); if (options.dbError) throw new Error("postgres://private:credential@server plus API secret"); const client = { ...connection }; connections.push(client); return client; }, report: stage => reports.push(stage),
  reportDatabase: options.reportDatabase || ((...args) => databaseReports.push(args)) });
  const env = { ...base, ASSETS: { fetch: async request => { calls.push({ type: "asset", url: request.url }); return new Response("fixture login shell"); } } };
  return { worker: createConsole({base: worker}), env, calls, queries, transactions, reports, databaseReports, connections, lifecycle, state, get closed() { return closed; } };
}
async function get(fixture, path, jwt, headers = {}) {
  return fixture.worker.fetch(new Request(base.CONSOLE_ORIGIN + path, { headers: { ...(jwt ? { "Cf-Access-Jwt-Assertion": jwt } : {}), ...headers } }), fixture.env);
}
async function post(fixture, jwt, csrf, action = "pause", headers = {}, fields = {}) {
  return fixture.worker.fetch(new Request(base.CONSOLE_ORIGIN + "/api/control", { method: "POST", headers: { "Cf-Access-Jwt-Assertion": jwt,
    Origin: base.CONSOLE_ORIGIN, "X-CSRF-Token": csrf, "Content-Type": "application/json", ...headers }, body: JSON.stringify({ action, ...fields }) }), fixture.env);
}

test("missing operational configuration refuses private access without any network", async () => {
  const jwt = await token();
  for (const field of ["OWNER_EMAIL", "TEAM_DOMAIN", "POLICY_AUD", "CONSOLE_ORIGIN", "HYPERDRIVE", "HYPERDRIVE_CACHE_DISABLED"]) {
    const fixture = setup(); delete fixture.env[field];
    assert.equal((await get(fixture, "/api/overview", jwt)).status, 503); assert.deepEqual(fixture.calls, []);
  }
  for (const badTeam of ["http://fixture.cloudflareaccess.com", "https://evil.test", "https://fixture.cloudflareaccess.com/path", "https://fixture.cloudflareaccess.com@evil.test"]) {
    const fixture = setup(); fixture.env.TEAM_DOMAIN = badTeam;
    assert.equal((await get(fixture, "/api/session", jwt)).status, 503); assert.deepEqual(fixture.calls, []);
  }
});
test("only a public login shell is available without assertion; every API and app asset is protected", async () => {
  const fixture = setup();
  assert.equal((await get(fixture, "/")).status, 200);
  assert.match(fixture.calls[0].url, /\/login.html$/);
  for (const path of ["/api/session", "/api/overview", "/api/posts", "/api/runs", "/api/trends", "/api/deployment", "/app.js", "/style.css", "/index.html"]) {
    const response = await get(fixture, path, null, { "Cf-Access-Authenticated-User-Email": base.OWNER_EMAIL });
    assert.equal(response.status, 401); assert.equal(response.headers.get("cache-control"), "no-store, private, max-age=0");
  }
  assert.equal(fixture.calls.length, 1);
});
test("owner app JWT needs correct signature, issuer, one audience and fresh numeric time claims", async () => {
  for (const overrides of [{ email: "other@example.org" }, { iss: "https://evil.cloudflareaccess.com" }, { aud: "otheraudience" }, { aud: [base.POLICY_AUD, "extra"] },
    { exp: NOW / 1000 }, { exp: "future" }, { iat: NOW / 1000 + 1 }, { nbf: NOW / 1000 + 1 }, { type: "service" }]) {
    const fixture = setup(); assert.equal((await get(fixture, "/api/overview", await token(overrides))).status, 403); assert.deepEqual(fixture.calls, []);
  }
  for (const header of [{ alg: "none" }, { alg: "HS256" }, { jku: "https://evil.test/keys" }, { crit: ["danger"] }, { kid: "unrecognized" }]) {
    const fixture = setup(); assert.equal((await get(fixture, "/api/overview", await token({}, header))).status, 403); assert(!fixture.calls.some(c => c.type === "database"));
  }
  const fixture = setup(), signed = await token();
  const tampered = signed.slice(0, -8) + "AAAAAAAA";
  assert.equal((await get(fixture, "/api/overview", tampered)).status, 403); assert(!fixture.calls.some(c => c.type === "database"));
});
test("Access failure diagnostics report exactly one fixed stage and never input or exception text", async () => {
  const privateText = "fixture-private-do-not-report";
  const signed = await token({ private_debug_claim: privateText });
  const cases = [
    { stage: "token_parse", jwt: "invalid." + privateText + ".invalid" },
    { stage: "header", jwt: await token({ private_debug_claim: privateText }, { jku: "https://invalid.example/" + privateText }) },
    { stage: "claims", jwt: await token({ email: privateText + "@example.org" }) },
    { stage: "jwks_fetch", jwt: signed, fetcher: async () => { throw new Error(privateText + signed); } },
    { stage: "jwks_parse", jwt: signed, fetcher: async () => new Response(privateText, { headers: { "Content-Type": "application/json" } }) },
    { stage: "key", jwt: await token({ private_debug_claim: privateText }, { kid: "missing-key" }) },
    { stage: "signature", jwt: signed.slice(0, -8) + "AAAAAAAA" },
  ];
  for (const sample of cases) {
    const reports = [];
    const verify = accessVerifier(sample.fetcher || (async () => Response.json({ keys: [PUBLIC] })),
      () => NOW, (...args) => reports.push(args));
    await assert.rejects(verify(new Request(base.CONSOLE_ORIGIN, {
      headers: { "Cf-Access-Jwt-Assertion": sample.jwt, "X-Private-Fixture": privateText },
    }), { team: base.TEAM_DOMAIN, owner: base.OWNER_EMAIL, aud: base.POLICY_AUD }), error => {
      assert.equal(error.status, 403);
      assert.equal(error.message, "登录凭据无效或没有访问权限");
      return true;
    });
    assert.deepEqual(reports, [[sample.stage]]);
    const logged = JSON.stringify(reports);
    for (const secret of [privateText, sample.jwt, base.OWNER_EMAIL, base.TEAM_DOMAIN, PUBLIC.n, PUBLIC.kid]) assert.ok(!logged.includes(secret));
  }
});
test("createWorker forwards only the safe Access stage while denying every private query", async () => {
  const fixture = setup();
  const response = await get(fixture, "/api/overview", await token({ email: "other-private@example.org" }));
  assert.equal(response.status, 403);
  assert.deepEqual(fixture.reports, ["claims"]);
  assert.deepEqual(fixture.calls, []);
  assert.deepEqual(await response.json(), { error: "登录凭据无效或没有访问权限" });
});
test("default diagnostic writes a fixed stage only; reporting failures remain denied", async () => {
  const logs = [], original = console.warn;
  console.warn = (...values) => logs.push(values);
  const settings = { team: base.TEAM_DOMAIN, owner: base.OWNER_EMAIL, aud: base.POLICY_AUD };
  try {
    const verify = accessVerifier(async () => { throw new Error("must not fetch"); }, () => NOW);
    await assert.rejects(verify(new Request(base.CONSOLE_ORIGIN, { headers: { "Cf-Access-Jwt-Assertion": "private-invalid-token" } }), settings), error => error.status === 403);
    assert.deepEqual(logs, [["console_access_verification_failed=token_parse"]]);
  } finally { console.warn = original; }
  const throws = accessVerifier(async () => { throw new Error("must not fetch"); }, () => NOW, () => { throw new Error("fixture-secret-reporter-error"); });
  await assert.rejects(throws(new Request(base.CONSOLE_ORIGIN, { headers: { "Cf-Access-Jwt-Assertion": "private-invalid-token" } }), settings), error => {
    assert.equal(error.status, 403);
    assert.equal(error.message, "登录凭据无效或没有访问权限");
    return true;
  });
});
test("valid owner sessions and absent assertions never emit failure diagnostics", async () => {
  const fixture = setup();
  assert.equal((await get(fixture, "/api/session", await token())).status, 200);
  assert.equal((await get(fixture, "/api/session")).status, 401);
  assert.deepEqual(fixture.reports, []);
});
test("valid session is database-free, no-store, CSRF opaque and JWKS only comes from configured team", async () => {
  const fixture = setup(), jwt = await token();
  const response = await get(fixture, "/api/session", jwt), session = await response.json();
  assert.deepEqual(session.identity, { email: base.OWNER_EMAIL }); assert.match(session.csrf_token, /^[a-f0-9]{64}$/);
  assert(!JSON.stringify(session).includes(jwt)); assert.equal(fixture.calls.length, 1);
  assert.equal(fixture.calls[0].url, base.TEAM_DOMAIN + "/cdn-cgi/access/certs"); assert.equal(fixture.calls[0].init.redirect, "manual");
  await get(fixture, "/api/session", jwt); assert.equal(fixture.calls.length, 1);
  assert.match(response.headers.get("content-security-policy"), /frame-ancestors 'none'/);
  assert.equal(response.headers.get("access-control-allow-origin"), null);
});
test("JWKS manual redirect mode rejects every 3xx without following or consuming its body", async () => {
  const jwt = await token(), settings = { team: base.TEAM_DOMAIN, owner: base.OWNER_EMAIL, aud: base.POLICY_AUD };
  for (let status = 300; status < 400; status++) {
    const calls = [], reports = [];
    let consumed = false;
    const verify = accessVerifier(async (url, init) => {
      calls.push({ url, init });
      return { status, ok: false, headers: new Headers({ "Content-Type": "application/json", Location: "https://untrusted.example/fixture-private" }),
        text: async () => { consumed = true; return JSON.stringify({ keys: [PUBLIC] }); } };
    }, () => NOW, stage => reports.push(stage));
    await assert.rejects(verify(new Request(base.CONSOLE_ORIGIN, { headers: { "Cf-Access-Jwt-Assertion": jwt } }), settings), error => {
      assert.equal(error.status, 403);
      assert.equal(error.message, "登录凭据无效或没有访问权限");
      return true;
    });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, base.TEAM_DOMAIN + "/cdn-cgi/access/certs");
    assert.equal(calls[0].init.redirect, "manual");
    assert.equal(consumed, false);
    assert.deepEqual(reports, ["jwks_fetch"]);
  }
});
test("overview uses read-only scoped SQL and actual usage with canonical UTC boundaries", async () => {
  const fixture = setup(), response = await get(fixture, "/api/overview", await token()), body = await response.json();
  assert.equal(response.status, 200); assert.equal(body.control.paused, true); assert.equal(body.counts.ready, 2); assert.equal(body.usage.day.effective_usd, 0.04);
  assert.equal(body.usage.day.unconfirmed, 1); assert.equal(body.schedule, null); assert.equal(body.usage_timezone, "UTC");
  assert.equal(fixture.transactions[0].mode, "read only"); assert.equal(fixture.queries[0].query, "SET LOCAL search_path TO xautoposter"); assert.equal(fixture.closed, 1);
  const records = fixture.queries.filter(q => q.query.includes("FROM api_usage"));
  assert.equal(records[0].values[0], "2026-10-13T00:00:00+00:00"); assert.equal(records[1].values[0], "2026-10-01T00:00:00+00:00");
  assert(records.every(q => q.query.includes("provider='openai'")));
});
test("legacy UTC TEXT timestamps become browser-compatible ISO values across control, posts and runs", async () => {
  const old = "2026-10-12 06:29:21.684153+00", normalized = "2026-10-12T06:29:21.684Z", canonical = "2026-10-13T00:00:00+00:00";
  const fixture = setup({ updatedAt: old, posts: [{ id: "legacy-post", topic: "Fixture", text: "Reviewed fixture", status: "queued", quality_score: 92, value_score: 90,
    generated_at: old, expires_at: canonical, due_at: old, submitted_at: old, published_at: old }],
  runs: [{ id: "legacy-run", status: "complete", started_at: old, finished_at: old, stats_json: "{}" }] });
  const jwt = await token(), overview = await (await get(fixture, "/api/overview", jwt)).json();
  assert.equal(overview.control.updated_at, normalized);
  assert.equal(overview.usage.day.effective_usd, 0.04);
  const posts = await (await get(fixture, "/api/posts?status=queued", jwt)).json();
  for (const field of ["generated_at", "due_at", "submitted_at", "published_at"]) assert.equal(posts.posts[0][field], normalized);
  assert.equal(posts.posts[0].expires_at, canonical);
  const runs = await (await get(fixture, "/api/runs", jwt)).json();
  assert.equal(runs.runs[0].started_at, normalized);
  assert.equal(runs.runs[0].finished_at, normalized);
  assert.deepEqual(fixture.databaseReports, []);
});
test("legacy normalization accepts only known valid UTC format and rejects impossible or unsafe dates", async () => {
  const jwt = await token();
  const cases = [["2026-10-12 06:29:21+00", "2026-10-12T06:29:21.000Z"], ["2026-10-12 06:29:21.1+00", "2026-10-12T06:29:21.100Z"],
    ["2024-02-29 06:29:21.123456+00", "2024-02-29T06:29:21.123Z"], ["2026-02-30 06:29:21+00", null], ["2026-13-12 06:29:21+00", null],
    ["2026-10-12 24:00:00+00", null], ["2026-10-12 06:29:61+00", null], ["2026-10-12 06:29:21.1234567+00", null],
    ["2026-10-12 06:29:21+08", null], ["2026-10-12 06:29:21+00 trailing-private", null], ["private arbitrary date", null], ["invalid", null],
    [null, null], [123, null], [new Date(NOW), null], [new Date(NaN), null], [{ toString() { throw new Error("must not coerce a private object"); } }, null]];
  for (const [updatedAt, expected] of cases) {
    const fixture = setup({ updatedAt }), response = await get(fixture, "/api/overview", jwt);
    assert.equal(response.status, 200);
    assert.equal((await response.json()).control.updated_at, expected);
    assert.deepEqual(fixture.databaseReports, []);
  }
});
test("overview computes server-only exact daily schedule and never returns seed; bad schedule stays unavailable", async () => {
  const fixture = setup(), jwt = await token();
  const seed = "a".repeat(64);
  fixture.env.SCHEDULE_JSON = JSON.stringify({ mode: "random_daily", daily_target: 15, minimum_gap_minutes: 45, timezone: "Asia/Shanghai", random_seed: seed });
  const body = await (await get(fixture, "/api/overview", jwt)).json();
  assert.equal(body.schedule.days.length, 2); assert.equal(body.schedule.days[0].date, "2026-10-13");
  assert.equal(body.schedule.days[0].slots.length, 15); assert(body.schedule.days.every(day => day.slots.every(slot => !slot.endsWith(":00"))));
  assert(!JSON.stringify(body).includes(seed)); assert(!JSON.stringify(body).includes("random_seed"));
  fixture.env.SCHEDULE_JSON = JSON.stringify({ mode: "random_daily", daily_target: 15 });
  const unavailable = await (await get(fixture, "/api/overview", jwt)).json(); assert.equal(unavailable.schedule, null);
});
test("read lists never return evidence, private drafts, raw errors or unapproved statuses", async () => {
  const fixture = setup(), jwt = await token();
  const posts = await (await get(fixture, "/api/posts?status=queued", jwt)).json();
  assert.equal(posts.posts[0].quality_score, 92); assert.match(posts.posts[0].text, /<img/); assert(!JSON.stringify(posts).includes("evidence_json")); assert(!JSON.stringify(posts).includes("credential"));
  const runs = await (await get(fixture, "/api/runs", jwt)).json(); assert.deepEqual(runs.runs[0].stats, { generated: 1 });
  for (const path of ["/api/posts?status=drafted", "/api/posts?status=ready&status=queued", "/api/posts?status=ready&sql=DELETE", "/api/posts?status=ready%27%3BDROP+TABLE+posts"]) {
    const count = fixture.queries.length; assert.equal((await get(fixture, path, jwt)).status, 400); assert.equal(fixture.queries.length, count);
  }
});
test("post media exposes only cited public attachments and a safe fallback status", async () => {
  const source = "https://example.org/original", asset = "https://cdn.example.org/photo.jpg";
  const evidence = { claims: [{ source_id: "cited", quote: "private claim metadata" }],
    news: [{ id: "cited", url: source, summary: "private source evidence" }, { id: "uncited", url: "https://example.org/unrelated" }],
    media: [{ type: "image", url: asset, source_url: source, alt_text: "private media metadata" },
      { type: "video", url: "https://cdn.example.org/clip.mp4", source_url: "https://example.org/unrelated" },
      { type: "image", url: "https://cdn.example.org/private.jpg?token=credential", source_url: source },
      { type: "image", url: "javascript:alert(1)", source_url: source },
      { type: "image", url: "https://127.0.0.1/private.jpg", source_url: source }],
    media_delivery: { status: "text_fallback", reason: "media_rejected", error: "private raw error" } };
  const fixture = setup({ posts: [{ id: "media-post", text: "有来源的正文\n" + source, status: "queued", evidence_json: JSON.stringify(evidence) }] });
  const response = await get(fixture, "/api/posts?status=queued", await token());
  const result = await response.json();
  assert.deepEqual(result.posts[0].media, [{ type: "image", url: asset, source_url: source }]);
  assert.deepEqual(result.posts[0].media_delivery, { status: "text_fallback", reason: "media_rejected" });
  assert.doesNotMatch(JSON.stringify(result), /private|credential|evidence_json|claims|summary|unrelated/);
  assert.match(response.headers.get("content-security-policy"), /img-src 'self';/);
  assert(fixture.calls.every(call => ["jwks", "database"].includes(call.type)));
  const unattributed = setup({ posts: [{ id: "media-post", text: "正文缺少来源链接", status: "queued", evidence_json: JSON.stringify(evidence) }] });
  assert.equal((await (await get(unattributed, "/api/posts?status=queued", await token())).json()).posts[0].media, undefined);
});
test("deployment view requires owner auth and only reads bounded private status", async () => {
  const fixture = setup({ deployment: [{ created_at: '2026-10-13T03:22:00Z', message: JSON.stringify({
    version: 1, repository: 'lesanderst2of-hash/x-', status: 'deployed', online_sha: 'a'.repeat(40),
    latest_sha: 'b'.repeat(40), last_checked_at: '2026-10-13T03:22:00Z', token: 'private-token' }) }] });
  const result = await (await get(fixture, '/api/deployment', await token())).json();
  assert.equal(result.deployment.online_sha, 'a'.repeat(40)); assert.equal(result.deployment.stale, false);
  assert(!JSON.stringify(result).includes('private-token'));
  assert(fixture.transactions.every(t => t.mode === 'read only'));
  assert(!fixture.queries.some(q => /^(INSERT|UPDATE|DELETE)/.test(q.query)));
});
test("actual project supply contract is projected without leaking source IDs or private diagnostics", async () => {
  const fixture = setup({ runs: [{ id: "run-project", status: "complete", started_at: "2026-10-13T00:00:00Z",
    finished_at: "2026-10-13T00:00:00Z", stats_json: JSON.stringify({ project_supply: {
      configured_sources: 2, source_counts: {
        "private-path-or-id-1": { sampled_items: 3, valid_snapshots: 2, rejection_counts: { project_evidence_expired: 1 } },
        "private-path-or-id-2": { sampled_items: 2, valid_snapshots: 2 },
      }, eligible_candidates: 4, rank_input: 4, ranked: null, eligible: null, selected: 1,
      rejection_counts: { project_evidence_expired: 1, "/private/path/secret": 2 },
    } }) }] });
  const response = await get(fixture, "/api/runs", await token()), body = await response.json();
  assert.equal(response.status, 200);
  assert.deepEqual(body.runs[0].stats.project_supply, { configured_sources: 2, eligible_candidates: 4,
    rank_input: 4, selected: 1, source_counts: { sampled_items: 5, valid_snapshots: 4 },
    rejection_counts: { project_evidence_expired: 1 } });
  assert.doesNotMatch(JSON.stringify(body), /private|path|secret/);
  assert(fixture.transactions.every(transaction => transaction.mode === "read only"));
  assert(fixture.calls.every(call => ["jwks", "database"].includes(call.type)));
});
test("registration template download requires the existing owner session and no database access", async () => {
  const fixture = setup();
  assert.equal((await get(fixture, "/owned-media-template.json")).status, 401);
  assert.equal((await get(fixture, "/owned-media-template.json", await token())).status, 200);
  assert.equal(fixture.calls.filter(call => call.type === "asset").length, 1);
  assert.match(fixture.calls.find(call => call.type === "asset").url, /\/owned-media-template\.json$/);
  assert.equal(fixture.queries.length, 0);
});
test("real pipeline run counters are whitelisted as bounded integers without leaking checkpoint bodies", async () => {
  const counters = { collected: 25, selected_topics: 3, submitted: 2, fresh_candidates: 10, queue_size: 5,
    available_slots: 15, generated: 3, editorial_source_rejections: 2, x_trend_candidates: 7 };
  const fixture = setup({ runs: [{ id: "fixture-production", status: "complete", started_at: "2026-10-13T00:00:00+00:00",
    stats_json: JSON.stringify({ ...counters, published: 1000001, rejected: 1.5, expired: -1,
      x_trends: { sample_count: 10, requests_attempted: 2, requests_completed: 2, records: [{ text: "private sampled body" }] },
      payload_json: "unapproved draft", database_url: "postgres://credential" }) }] });
  const body = await (await get(fixture, "/api/runs", await token())).json();
  assert.deepEqual(body.runs[0].stats, { ...counters, x_sample_count: 10, x_requests_attempted: 2, x_requests_completed: 2 });
  assert(!JSON.stringify(body).includes("private sampled")); assert(!JSON.stringify(body).includes("unapproved")); assert(!JSON.stringify(body).includes("postgres"));
});
test("run generation diagnostics retain safe rejection codes and keep private AI reasons out", async () => {
  const fixture = setup({ runs: [{ id: "style-diagnostics", status: "complete", started_at: "2026-10-13T00:00:00Z",
    stats_json: JSON.stringify({ generated: 0, writing_version: "zh-evidence-led-variety-6", generation_stage: "persist",
      editorial_outcome: "audit_rejected", drafts_returned: 2, drafts_accepted: 2, reviews_returned: 2, audit_approved: 0,
      audit_rejection_reasons: { style_generic_stance_tail: 1, unsupported_facts: 1, "unapproved draft": 3 },
      writing_structure: { version: 2, sample_count: 12, report_then_stance_count: 9, paragraph_counts: { 2: 9 },
        ending_counts: { question: 4, "private quoted text": 2 }, soft_reminders: ["private model text"] },
      reason: "private review reason", payload_json: "private checkpoint", source: "private source" }) }] });
  const response = await get(fixture, "/api/runs", await token()), body = await response.json();
  assert.equal(response.status, 200);
  assert.deepEqual(body.runs[0].stats, { generated: 0, writing_version: "zh-evidence-led-variety-6", generation_stage: "persist",
    editorial_outcome: "audit_rejected", drafts_returned: 2, drafts_accepted: 2, reviews_returned: 2, audit_approved: 0,
    audit_rejection_reasons: { unsupported_facts: 1, style_generic_stance_tail: 1 },
    writing_structure: { version: 2, sample_count: 12, report_then_stance_count: 9, paragraph_counts: { 2: 9 }, ending_counts: { question: 4 } } });
  assert.doesNotMatch(JSON.stringify(body), /private|unapproved|payload_json|soft_reminders|reason":/);
  assert(fixture.transactions.every(transaction => transaction.mode === "read only"));
  assert(fixture.calls.every(call => ["jwks", "database"].includes(call.type)));
});
test("malformed run diagnostics do not become zero counts or leak unsupported version strings", async () => {
  const fixture = setup({ runs: [{ id: "unknown-style", status: "complete", started_at: "2026-10-13T00:00:00Z",
    stats_json: JSON.stringify({ generated: 0, writing_version: "private version", generation_stage: "private stage",
      editorial_outcome: "private outcome", audit_approved: null, drafts_accepted: "0", reviews_returned: -1,
      writing_structure: { version: 2, sample_count: 0, report_then_stance_count: null, paragraph_counts: { 2: -1 } },
      audit_rejection_reasons: { unsupported_facts: true, style_generic_stance_tail: "1" } }) }] });
  const body = await (await get(fixture, "/api/runs", await token())).json();
  assert.deepEqual(body.runs[0].stats, { generated: 0, writing_structure: { version: 2, sample_count: 0 } });
  assert.doesNotMatch(JSON.stringify(body), /private/);
});
test("pause and resume require same-origin plus token-bound CSRF; rejected writes never connect", async () => {
  const fixture = setup(), jwt = await token(), { csrf_token } = await (await get(fixture, "/api/session", jwt)).json();
  for (const headers of [{ Origin: "https://evil.test" }, { Origin: "null" }, { "X-CSRF-Token": "wrong" }, { "Content-Type": "text/plain" }, { "Sec-Fetch-Site": "cross-site" }]) {
    const before = fixture.calls.length; assert.equal((await post(fixture, jwt, csrf_token, "pause", headers)).status, 403); assert.equal(fixture.calls.length, before);
  }
  assert.equal((await post(fixture, jwt, csrf_token, "pause", {}, { reason: "injected SQL" })).status, 400);
  assert.equal((await post(fixture, jwt, csrf_token, "pause", {}, { reason: "x".repeat(2000) })).status, 400);
  assert.equal((await post(fixture, jwt, csrf_token, "publish")).status, 400);
  assert(!fixture.calls.some(c => c.type === "database"));
});
test("write transaction locks production key and only changes control; Buffer queue notice remains truthful", async () => {
  const fixture = setup(), jwt = await token(), { csrf_token } = await (await get(fixture, "/api/session", jwt)).json();
  const response = await post(fixture, jwt, csrf_token, "resume"), body = await response.json();
  assert.equal(response.status, 200); assert.equal(body.control.paused, false); assert.match(body.notice, /Buffer 已排队帖子仍/);
  assert.equal(fixture.transactions[0].mode, "read write"); assert.equal(fixture.transactions[0].result, "committed"); assert.equal(fixture.closed, 1);
  assert.deepEqual(fixture.queries.find(q => q.query.includes("pg_try_advisory_xact_lock")).values, [739102445]);
  assert(fixture.queries.some(q => q.query.includes("status IN ('sending','uncertain')")));
  assert(fixture.queries.some(q => q.query.startsWith("UPDATE control")));
  assert(!fixture.queries.some(q => /UPDATE posts|DELETE|INSERT INTO posts/.test(q.query)));
});
test("unknown delivery or active pipeline refuses resume and rolls back without touching control", async () => {
  for (const options of [{ unresolved: 1 }, { lock: false }]) {
    const fixture = setup(options), jwt = await token(), { csrf_token } = await (await get(fixture, "/api/session", jwt)).json();
    const response = await post(fixture, jwt, csrf_token, "resume");
    assert.equal(response.status, 409);
    assert.equal((await response.json()).code, options.lock === false ? "worker_active" : "unresolved_posts");
    assert.equal(fixture.state.paused, 1); assert(!fixture.queries.some(q => q.query.startsWith("UPDATE")));
    assert.equal(fixture.transactions[0].result, "rolled_back"); assert.equal(fixture.closed, 1);
    assert.deepEqual(fixture.databaseReports, []);
  }
});
test("database exception bodies and credentials never reach clients", async () => {
  const fixture = setup({ dbError: true }), response = await get(fixture, "/api/overview", await token());
  assert.equal(response.status, 503); const body = await response.text(); assert(!body.includes("postgres")); assert(!body.includes("credential"));
  assert.deepEqual(fixture.databaseReports, [["connect", "unknown"]]);
});
test("read-only transient closure before work rebuilds one client after cleanup and returns actual data", async () => {
  const jwt = await token();
  for (const stage of ["connect", "begin"]) {
    const error = Object.assign(new Error("fixture-private-close"), { code: "CONNECTION_CLOSED" });
    const fixture = setup({ dbFailures: [{ stage, error }, null] });
    const response = await get(fixture, "/api/overview", jwt);
    assert.equal(response.status, 200);
    assert.equal((await response.json()).counts.ready, 2);
    assert.equal(fixture.calls.filter(c => c.type === "database").length, 2);
    assert.equal(fixture.closed, stage === "connect" ? 1 : 2);
    assert.deepEqual(fixture.databaseReports, [[stage, "CONNECTION_CLOSED"]]);
    assert(fixture.transactions.every(t => t.mode === "read only"));
    assert.equal(fixture.queries.filter(q => q.query.startsWith("SELECT paused")).length, 1);
    if (stage === "begin") {
      assert.notEqual(fixture.connections[0], fixture.connections[1]);
      assert.deepEqual(fixture.lifecycle, ["connect:1", "begin:1", "end:1", "connect:2", "begin:2", "end:2"]);
    }
  }
});
test("a second read connection closure returns 503 without a third attempt", async () => {
  const jwt = await token();
  for (const stage of ["connect", "begin"]) {
    const error = Object.assign(new Error("fixture-private-close"), { code: "CONNECTION_CLOSED" });
    const fixture = setup({ dbFailures: [{ stage, error }, { stage, error }, null] });
    assert.equal((await get(fixture, "/api/runs", jwt)).status, 503);
    assert.equal(fixture.calls.filter(c => c.type === "database").length, 2);
    assert.equal(fixture.closed, stage === "connect" ? 0 : 2);
    assert.equal(fixture.queries.length, 0);
    assert.deepEqual(fixture.databaseReports, [[stage, "CONNECTION_CLOSED"], [stage, "CONNECTION_CLOSED"]]);
  }
});
test("write transactions never retry the same connect or begin closure", async () => {
  const jwt = await token();
  for (const stage of ["connect", "begin"]) {
    const fixture = setup({ dbFailures: [{ stage, error: Object.assign(new Error("fixture-private-close"), { code: "CONNECTION_CLOSED" }) }, null] });
    const { csrf_token } = await (await get(fixture, "/api/session", jwt)).json();
    assert.equal((await post(fixture, jwt, csrf_token, "resume")).status, 503);
    assert.equal(fixture.calls.filter(c => c.type === "database").length, 1);
    assert.equal(fixture.state.paused, 1);
    assert.equal(fixture.queries.length, 0);
    assert(fixture.transactions.every(t => t.mode === "read write"));
    assert.deepEqual(fixture.databaseReports, [[stage, "CONNECTION_CLOSED"]]);
  }
});
test("read permissions, unknown failures and closures after begin are never retried", async () => {
  const jwt = await token();
  for (const [stage, code] of [["begin", "42501"], ["begin", "42P01"], ["begin", "58000"], ["begin", "CONNECT_TIMEOUT"], ["begin", "fixture-private-code"],
    ["settings", "CONNECTION_CLOSED"], ["read", "CONNECTION_CLOSED"]]) {
    const fixture = setup({ dbFailures: [{ stage, error: Object.assign(new Error("fixture-private"), { code }) }, null] });
    assert.equal((await get(fixture, "/api/overview", jwt)).status, 503);
    assert.equal(fixture.calls.filter(c => c.type === "database").length, 1);
    assert.equal(fixture.closed, 1);
    assert.deepEqual(fixture.databaseReports, [[stage, code === "fixture-private-code" ? "unknown" : code]]);
  }
});
test("cleanup closure never masks a business refusal and never triggers a retry", async () => {
  const fixture = setup({ lock: false, dbEndError: Object.assign(new Error("fixture-private-cleanup"), { code: "CONNECTION_CLOSED" }) });
  const jwt = await token(), { csrf_token } = await (await get(fixture, "/api/session", jwt)).json();
  const response = await post(fixture, jwt, csrf_token, "resume");
  assert.equal(response.status, 409);
  assert.equal((await response.json()).code, "worker_active");
  assert.equal(fixture.state.paused, 1);
  assert.equal(fixture.calls.filter(c => c.type === "database").length, 1);
  assert.equal(fixture.closed, 1);
  assert.deepEqual(fixture.databaseReports, [["end", "CONNECTION_CLOSED"]]);
});
test("database diagnostics report fixed connect, begin, settings, read, write and end stages without exception data", async () => {
  const secret = "fixture-private-database-do-not-log", jwt = await token();
  const cases = [["connect", "CONNECT_TIMEOUT"], ["begin", "58000"], ["settings", "42501"], ["read", "42P01"], ["write", "42883"], ["end", "CONNECTION_CLOSED"]];
  for (const [stage, code] of cases) {
    let forbiddenReads = 0;
    const error = Object.assign(new Error(secret + " postgres://fixture:password@private.invalid/db"), { code });
    for (const field of ["query", "parameters", "address", "port", "stack", "detail", "hint", "connectionString"]) {
      Object.defineProperty(error, field, { configurable: true, get() { forbiddenReads++; throw new Error(secret); } });
    }
    const fixture = setup({ dbFailure: { stage, error } });
    let response;
    if (stage === "write") {
      const { csrf_token } = await (await get(fixture, "/api/session", jwt)).json();
      response = await post(fixture, jwt, csrf_token, "resume");
      assert.equal(fixture.state.paused, 1);
      assert(!fixture.queries.some(q => q.query.startsWith("UPDATE") || q.query.startsWith("INSERT")));
    } else response = await get(fixture, "/api/overview", jwt);
    assert.equal(response.status, stage === "end" ? 200 : 503);
    if (stage === "end") assert.equal((await response.json()).control.paused, true);
    else assert.deepEqual(await response.json(), { error: "服务暂不可用，请稍后刷新" });
    assert.deepEqual(fixture.databaseReports, [[stage, code]]);
    assert.equal(fixture.calls.filter(c => c.type === "database").length, 1);
    assert.equal(fixture.closed, stage === "connect" ? 0 : 1);
    assert.equal(forbiddenReads, 0);
    const logged = JSON.stringify(fixture.databaseReports);
    for (const value of [secret, jwt, base.OWNER_EMAIL, base.HYPERDRIVE.connectionString, "postgres://", "private.invalid"]) assert(!logged.includes(value));
  }
});
test("database diagnostic codes use a fixed whitelist and unknown cannot leak an attacker controlled code", async () => {
  const jwt = await token();
  const allowed = ["CONNECT_TIMEOUT", "CONNECTION_CLOSED", "CONNECTION_DESTROYED", "CONNECTION_ENDED", "ECONNRESET", "ECONNREFUSED", "ETIMEDOUT", "EPIPE", "ENOTFOUND", "EAI_AGAIN",
    "08000", "08001", "08003", "08004", "08006", "08007", "08P01", "28000", "28P01", "3D000", "3F000", "40001", "40P01", "53300",
    "57014", "57P01", "57P02", "57P03", "58000", "55P03", "42501", "42P01", "42883", "42601", "42804", "26000", "25P02", "25006"];
  for (const code of [...allowed, "08002", "08099", "42883\nfixture-private", "postgres://fixture:password@private.invalid/db", 42501, null, undefined, { toString() { throw new Error("fixture-private"); } }]) {
    const fixture = setup({ dbFailure: { stage: "settings", error: Object.assign(new Error("fixture-private"), { code }) } });
    assert.equal((await get(fixture, "/api/overview", jwt)).status, 503);
    assert.deepEqual(fixture.databaseReports, [["settings", allowed.includes(code) ? code : "unknown"]]);
  }
  const getterError = new Error("fixture-private");
  Object.defineProperty(getterError, "code", { get() { throw new Error("fixture-private-code-getter"); } });
  const fixture = setup({ dbFailure: { stage: "begin", error: getterError } });
  assert.equal((await get(fixture, "/api/overview", jwt)).status, 503);
  assert.deepEqual(fixture.databaseReports, [["begin", "unknown"]]);
  let codeReads = 0;
  const rotatingError = new Error("fixture-private");
  Object.defineProperty(rotatingError, "code", { get() { return ++codeReads === 1 ? "CONNECT_TIMEOUT" : "fixture-private-code"; } });
  const rotating = setup({ dbFailure: { stage: "begin", error: rotatingError } });
  assert.equal((await get(rotating, "/api/overview", jwt)).status, 503);
  assert.deepEqual(rotating.databaseReports, [["begin", "CONNECT_TIMEOUT"]]);
  assert.equal(codeReads, 1);
});
test("default database log contains only safe constants and a throwing reporter does not affect refusal or cleanup", async () => {
  const logs = [], original = console.warn, jwt = await token();
  console.warn = (...values) => logs.push(values);
  try {
    const worker = createWorker({ clock: () => NOW, fetcher: async () => Response.json({ keys: [PUBLIC] }),
      connect: async () => { throw Object.assign(new Error("postgres://fixture:private@private.invalid/db"), { code: "CONNECT_TIMEOUT", query: "private SQL", parameters: ["private"] }); } });
    const response = await worker.fetch(new Request(base.CONSOLE_ORIGIN + "/api/overview", { headers: { "Cf-Access-Jwt-Assertion": jwt } }), base);
    assert.equal(response.status, 503);
    assert.deepEqual(logs, [["console_database_failed=connect:CONNECT_TIMEOUT"]]);
  } finally { console.warn = original; }
  for (const reportDatabase of [() => { throw new Error("fixture-private-reporter-failure"); }, async () => { throw new Error("fixture-private-async-reporter-failure"); }]) {
    const fixture = setup({ dbFailure: { stage: "begin", error: Object.assign(new Error("fixture-private"), { code: "CONNECT_TIMEOUT" }) }, reportDatabase });
    const response = await get(fixture, "/api/overview", jwt);
    assert.equal(response.status, 503);
    assert.deepEqual(await response.json(), { error: "服务暂不可用，请稍后刷新" });
    assert.equal(fixture.closed, 1);
    assert.equal(fixture.calls.filter(c => c.type === "database").length, 1);
  }
});
test("a cleanup failure preserves a confirmed control commit and is never retried", async () => {
  const fixture = setup({ dbFailure: { stage: "end", error: Object.assign(new Error("fixture-private-end"), { code: "CONNECTION_DESTROYED" }) } });
  const jwt = await token(), { csrf_token } = await (await get(fixture, "/api/session", jwt)).json();
  const response = await post(fixture, jwt, csrf_token, "resume");
  assert.equal(response.status, 200);
  assert.equal((await response.json()).control.paused, false);
  assert.equal(fixture.state.paused, 0);
  assert.equal(fixture.transactions[0].result, "committed");
  assert.equal(fixture.queries.filter(q => q.query.startsWith("UPDATE control")).length, 1);
  assert.equal(fixture.queries.filter(q => q.query.startsWith("INSERT INTO events")).length, 1);
  assert.deepEqual(fixture.databaseReports, [["end", "CONNECTION_DESTROYED"]]);
  assert.equal(fixture.closed, 1);
});
test("successful requests and authentication failures do not emit database failure diagnostics", async () => {
  const fixture = setup();
  assert.equal((await get(fixture, "/api/overview", await token())).status, 200);
  assert.equal((await get(fixture, "/api/overview", await token({ email: "other@example.org" }))).status, 403);
  assert.equal((await get(fixture, "/api/overview")).status, 401);
  assert.deepEqual(fixture.databaseReports, []);
});
test("tracking is disabled by default and doesn't query or trigger X/AI/Buffer", async () => {
  const fixture = setup(), response = await get(fixture, "/api/trends", await token()), body = await response.json();
  assert.equal(body.result.status, "disabled"); assert.deepEqual(body.result.records, []);
  assert.equal(fixture.queries.length, 0); assert.equal(fixture.calls.length, 1);
});
test("bounded snapshots keep safe original text and exclude private metadata; expired and wrong pools stay empty", () => {
  const expected = { enabled: true, scope: "币圈公开观察池", scope_hash: "a".repeat(64), config_fingerprint: "b".repeat(64), max_snapshot_age_hours: 3 };
  const report = { version: 1, status: "sampled", source: "X official recent-search sampled posts", scope: expected.scope, scope_hash: expected.scope_hash, config_fingerprint: expected.config_fingerprint,
    checked_at: "2026-10-13T03:00:00+00:00", observed_at: "2026-10-13T03:00:00+00:00", sample_count: 1, query: "private query", credentials: "not exposed",
    records: [{ id: "123", author_id: "456", author_handle: "fixture", author_name: "原帖作者", identity_source: "api_expansion", url: "https://x.com/fixture/status/123", text: "<script>这也是纯文本原帖</script>",
      created_at: "2026-10-13T02:00:00+00:00", observed_at: "2026-10-13T03:00:00+00:00", metrics: { likes: 10, reposts: 1, replies: 2, quotes: 0, views: null }, total_interactions: 13,
      velocity_per_hour: null, growth: null, observations: [{ observed_at: "2026-10-13T03:00:00+00:00", metrics: { likes: 10, reposts: 1, replies: 2, quotes: 0, views: null } }],
      score: Math.round(100 * (0.65 * (1 - Math.exp(-13 / 100)) + 0.15 * (1 - 1 / 18)) * 100) / 100, context_complete: true, full_text: "private duplicate" }] };
  const value = sanitizeTrends(report, NOW, expected); assert.equal(value.status, "sampled"); assert.equal(value.records[0].text, report.records[0].text);
  assert(!JSON.stringify(value).includes("private")); assert(!JSON.stringify(value).includes("credentials"));
  assert.equal(sanitizeTrends(report, NOW + 4 * 3600000, expected).status, "expired");
  assert.equal(sanitizeTrends({ ...report, scope_hash: "c".repeat(64) }, NOW, expected).status, "invalid_snapshot");
  const fakeScore = structuredClone(report); fakeScore.records[0].score = 99;
  assert.equal(sanitizeTrends(fakeScore, NOW, expected).status, "invalid_snapshot");
  const fakeGrowth = structuredClone(report); fakeGrowth.records[0].velocity_per_hour = 888;
  assert.equal(sanitizeTrends(fakeGrowth, NOW, expected).status, "invalid_snapshot");
  report.records[0].url = "https://evil.test/"; assert.equal(sanitizeTrends(report, NOW, expected).status, "invalid_snapshot");
});

const python = JSON.parse(await readFile(new URL("./x-trends.fixture.json", import.meta.url), "utf8"));
for (const fixture of python.cases) {
  test("Python tracker contract: " + fixture.name, () => {
    const value = sanitizeTrends(fixture.report, Date.parse(fixture.now), fixture.expected);
    assert.equal(value.status, fixture.python_public.status);
    assert.equal(value.observed_at, fixture.python_public.observed_at);
    assert.equal(value.records.length, fixture.python_public.records.length);
    for (let index = 0; index < value.records.length; index++) {
      const record = value.records[index], original = fixture.python_public.records[index];
      for (const field of ["id", "url", "text", "author_id", "author_handle", "author_name", "created_at", "observed_at", "metrics", "total_interactions", "velocity_per_hour", "score", "context_complete"]) {
        assert.deepEqual(record[field], original[field], field + " must match actual Python output");
      }
      assert(!JSON.stringify(record).includes("scope_hash")); assert(!Object.hasOwn(record, "growth"));
      if (fixture.name === "first_missing_likes") { assert.equal(record.total_interactions, null); assert.equal(fixture.candidate_count, 0); }
      if (fixture.name === "second_valid_growth") {
        const context = Object.values(fixture.candidate_context)[0];
        assert.equal(record.velocity_per_hour, context.growth.interactions_per_hour);
        assert.equal(original.observations.length, 2);
      }
      if (fixture.name === "decreasing_counters_reset_baseline") { assert.equal(original.observations.length, 1); assert.equal(record.velocity_per_hour, null); }
    }
    const mismatched = { ...fixture.expected, config_fingerprint: "f".repeat(64) };
    assert.equal(sanitizeTrends(fixture.report, Date.parse(fixture.now), mismatched).status, "invalid_snapshot");
  });
}

const agentFixture=JSON.parse(await readFile(new URL('./x-agent-display.fixture.json',import.meta.url),'utf8'));
test('authenticated trends route reads latest Agent Reach attempt with no write, never an old success after failure',async()=>{
 const now=Date.parse(agentFixture.now),jwt=await token({iat:now/1000-30,exp:now/1000+600});
 for(const status of ['x_agent_reach_complete','x_agent_reach_failed','started']){
  const report=structuredClone(agentFixture.report);if(status==='x_agent_reach_failed'){report.status='failed';report.reason='rate_limited';}
  const f=setup({now,runs:[{status,stats_json:JSON.stringify({x_trends:report})}]});f.env.TRACKING_DISPLAY_JSON=JSON.stringify(agentFixture.expected);
  const res=await get(f,'/api/trends',jwt);assert.equal(res.status,200);const result=(await res.json()).result;
  assert.equal(result.status,status==='x_agent_reach_complete'?'sampled':status==='started'?'collecting':'failed');
  if(status!=='x_agent_reach_complete')assert.deepEqual(result.records,[]);
  assert(f.queries.some(q=>q.query.includes("bucket LIKE 'x-agent-reach:%'") && q.query.includes('LIMIT 1') && !q.query.includes("WHERE status=")));
  assert(f.transactions.every(t=>t.mode==='read only'));assert(!f.queries.some(q=>/^(INSERT|UPDATE|DELETE)/.test(q.query)));
 }
});


test("removed comment pages and writes are unavailable without opening a database", async () => {
  const fixture = setup(), jwt = await token();
  for (const path of ["/discovery", "/discovery.html", "/discovery.js", "/discovery.css", "/api/discovery", "/api/discovery/manual", "/api/discovery/edit"]) {
    for (const method of ["GET", "POST"]) {
      const response = await fixture.worker.fetch(new Request(base.CONSOLE_ORIGIN + path, {
        method, headers: {"Cf-Access-Jwt-Assertion": jwt},
      }), fixture.env);
      assert.equal(response.status, 404, method + " " + path);
      assert.match(response.headers.get("Cache-Control"), /no-store/);
    }
  }
  assert.equal(fixture.calls.filter(c => c.type === "database" || c.type === "asset").length, 0);
  assert.equal(fixture.queries.length, 0);
  assert.equal((await get(fixture, "/api/session", jwt)).status, 200);
  assert.equal((await get(fixture, "/app.js", jwt)).status, 200);
  assert.equal((await get(fixture, "/api/overview", jwt)).status, 200);
  assert.equal(fixture.calls.filter(c => c.type === "database").length, 1);
});
