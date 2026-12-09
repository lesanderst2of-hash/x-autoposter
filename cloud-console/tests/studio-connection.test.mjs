import test from 'node:test';
import assert from 'node:assert/strict';
import { inspectStudioConnection, STUDIO_AUDIT_ACCOUNT_ID } from '../scripts/inspect-studio-connection.mjs';

// All identities, tokens, URLs, database metadata, and responses below are offline fixtures.
const TOKEN = 'fixture-token-never-log';
const WORKER = 'x-content-studio-mcp';
const RESOURCE = `https://${WORKER}.unit-tests.workers.dev/mcp`;
const CONSOLE = 'https://x-autoposter-console.unit-tests.workers.dev';
const ISSUER = 'https://unit-tests.cloudflareaccess.com';
const OWNER = 'fixture-owner@example.com';
const AUD = 'a'.repeat(64), CONSOLE_AUD = 'b'.repeat(64);
const HD = 'c'.repeat(32), CONSOLE_HD = 'd'.repeat(32);
const APP = '11111111-1111-1111-1111-111111111111';
const PRIVATE_MARKER = 'DO_NOT_EXPOSE_OR_USE_PRIVATE_FIXTURE_VALUE';

function fixture() {
  const env = {
    CONTENT_MCP_ENABLED: 'true', CONTENT_WORKBENCH_ENABLED: 'true', HYPERDRIVE_CACHE_DISABLED: 'true',
    CONTENT_MCP_AUTH_MODE: 'cloudflare_managed_owner_app', CONTENT_MCP_OWNER_APP_POLICY_APPROVED: 'true',
    CONTENT_MCP_RESOURCE: RESOURCE, CONSOLE_ORIGIN: CONSOLE,
    CONTENT_MCP_ACCESS_ISSUER: ISSUER, CONTENT_MCP_MANAGED_OAUTH_ISSUER: ISSUER,
    CONTENT_MCP_ACCESS_AUD: AUD, CONTENT_MCP_ORIGINAL_CONSOLE_AUD: CONSOLE_AUD,
    CONTENT_MCP_OWNER_SUB: 'fixture-subject', CONTENT_MCP_OWNER_EMAIL: OWNER,
  };
  const app = {
    id: APP, aud: AUD, type: 'self_hosted', session_duration: '1h',
    destinations: [{ type: 'public', uri: new URL(RESOURCE).hostname }],
    oauth_configuration: { enabled: true,
      dynamic_client_registration: { enabled: true, allow_any_on_localhost: false, allow_any_on_loopback: false,
        allowed_uris: ['https://client.example.com/exact/approved-callback'] },
      grant: { access_token_lifetime: '15m', session_duration: '24h' } },
  };
  return {
    env, app, policies: [{ decision: 'allow', include: [{ email: { email: OWNER } }], require: [], exclude: [] }],
    subdomain: { enabled: true, previews_enabled: false },
    hyperdrive: { id: HD, caching: { disabled: true }, origin: { password: PRIVATE_MARKER, user: PRIVATE_MARKER } },
    preferredMissing: false, worker: WORKER, scripts: [], overrides: new Map(),
  };
}

function jsonResponse(result, resultInfo) {
  return new Response(JSON.stringify({ success: true, result, ...(resultInfo ? { result_info: resultInfo } : {}) }),
    { headers: { 'content-type': 'application/json' } });
}

function mockAPI(state) {
  const calls = [];
  const fetchImpl = async (input, options) => {
    const url = new URL(input), prefix = `/client/v4/accounts/${STUDIO_AUDIT_ACCOUNT_ID}`;
    assert.equal(url.origin, 'https://api.cloudflare.com');
    assert.ok(url.pathname.startsWith(prefix + '/'));
    assert.equal(options.method, 'GET');
    assert.equal(options.redirect, 'manual');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.cache, 'no-store');
    assert.equal(options.headers.Authorization, `Bearer ${TOKEN}`);
    assert.ok(options.signal instanceof AbortSignal);
    assert.equal(options.body, undefined);
    assert.equal(options.headers.Cookie, undefined);
    const path = url.pathname.slice(prefix.length);
    calls.push({ path, query: Object.fromEntries(url.searchParams) });
    if (state.overrides.has(path)) return state.overrides.get(path)(url, options);
    if (path === `/workers/scripts/${WORKER}/settings` && state.preferredMissing) {
      return new Response(PRIVATE_MARKER, { status: 404 });
    }
    if (path === `/workers/scripts/${state.worker}/settings`) {
      return jsonResponse({ bindings: [
        ...Object.entries(state.env).map(([name, text]) => ({ type: 'plain_text', name, text })),
        { type: 'plain_text', name: 'CONTENT_MCP_ACCESS_TOKEN', text: PRIVATE_MARKER },
        { type: 'secret_text', name: 'OTHER_SECRET', text: PRIVATE_MARKER },
        { type: 'hyperdrive', name: 'HYPERDRIVE', id: HD },
      ] });
    }
    if (path === '/workers/scripts/x-autoposter-console/settings') return jsonResponse({ bindings: [
      { type: 'hyperdrive', name: 'HYPERDRIVE', id: CONSOLE_HD },
      { type: 'secret_text', name: 'DATABASE_PASSWORD', text: PRIVATE_MARKER },
    ] });
    if (path === '/workers/scripts') return jsonResponse(state.scripts);
    if (path === `/workers/scripts/${state.worker}/subdomain`) return jsonResponse(state.subdomain);
    if (path === '/workers/subdomain') return jsonResponse({ subdomain: 'unit-tests' });
    if (path === `/hyperdrive/configs/${HD}`) return jsonResponse(state.hyperdrive);
    if (path === '/access/apps') {
      assert.ok([AUD, CONSOLE_AUD].includes(url.searchParams.get('aud')));
      const results = url.searchParams.get('aud') === AUD ? [{ id: APP, aud: AUD }] : [{
        id: '22222222-2222-2222-2222-222222222222', aud: CONSOLE_AUD, type: 'self_hosted', domain: new URL(CONSOLE).hostname,
      }];
      return jsonResponse(results, { page: Number(url.searchParams.get('page')), total_pages: 1 });
    }
    if (path === `/access/apps/${APP}`) return jsonResponse(state.app);
    if (path === `/access/apps/${APP}/policies`) return jsonResponse(state.policies, { page: 1, total_pages: 1 });
    throw new Error('Unrecognized fixture API route');
  };
  return { fetchImpl, calls };
}

function check(report, id) { return report.checks.find(item => item.id === id); }
async function audit(state = fixture(), extra = {}) {
  const api = mockAPI(state);
  const report = await inspectStudioConnection({ token: TOKEN, fetchImpl: api.fetchImpl, ...extra });
  return { report, calls: api.calls };
}

test('only official account GETs are made; verified configuration does not claim ChatGPT connection', async () => {
  const { report, calls } = await audit();
  assert.equal(report.status, 'ready');
  assert.equal(report.resource_url, RESOURCE);
  assert.equal(report.oauth_issuer, ISSUER);
  assert.equal(report.auth_mode, 'cloudflare_managed_owner_app');
  assert.equal(report.chatgpt_connection, 'unverified');
  assert.equal(report.read_only, true);
  assert.ok(calls.length <= 20);
  const output = JSON.stringify(report);
  for (const forbidden of [TOKEN, PRIVATE_MARKER, OWNER, 'fixture-subject', AUD, HD, 'DATABASE_PASSWORD', 'OTHER_SECRET']) {
    assert.ok(!output.includes(forbidden), `Private fixture data leaked: ${forbidden}`);
  }
  assert.equal(check(report, 'managed_oauth').status, 'pass');
  assert.equal(check(report, 'owner_policy').status, 'pass');
  assert.equal(check(report, 'resource_route').status, 'pass');
});

test('missing token returns blocked without making any network request', async () => {
  let called = false;
  const report = await inspectStudioConnection({ fetchImpl: async () => { called = true; throw new Error(); } });
  assert.equal(report.status, 'blocked');
  assert.equal(called, false);
  assert.equal(report.checks[0].reason, 'cloudflare_console_token_missing');
});

test('read-only audit honors explicit long-grant approval and rejects long publication configuration', async () => {
  const state=fixture();
  state.env.CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS='2592000';
  state.env.CONTENT_MCP_LONG_GRANT_APPROVED='true';
  let result=await audit(state);assert.equal(check(result.report,'auth_configuration').status,'pass');
  assert.equal(check(result.report,'approved_refresh_grant').status,'unknown');
  assert.equal(result.report.status,'unknown');
  state.app.oauth_configuration.grant.session_duration='720h';
  result=await audit(state);assert.equal(check(result.report,'approved_refresh_grant').status,'pass');assert.equal(result.report.status,'ready');
  delete state.app.oauth_configuration.grant.session_duration;
  result=await audit(state);assert.equal(check(result.report,'approved_refresh_grant').status,'unknown');
  assert.equal(result.report.chatgpt_connection,'unverified');assert.equal(result.report.read_only,true);
  state.env.CONTENT_MCP_LONG_GRANT_APPROVED='false';
  result=await audit(state);assert.equal(check(result.report,'auth_configuration').status,'unknown');
  state.env.CONTENT_MCP_LONG_GRANT_APPROVED='true';
  state.env.CONTENT_MANUAL_PUBLICATION_ENABLED='true';state.env.CONTENT_MCP_OWNER_PUBLICATION_APPROVED='true';
  result=await audit(state);assert.equal(check(result.report,'auth_configuration').status,'unknown');
});

test('API permission denial is unknown and never prints API error bodies', async () => {
  const state = fixture();
  state.overrides.set(`/workers/scripts/${WORKER}/settings`, () => new Response(PRIVATE_MARKER, { status: 403 }));
  const { report, calls } = await audit(state);
  assert.equal(report.status, 'unknown');
  assert.equal(report.resource_url, null);
  assert.equal(check(report, 'worker_settings').reason, 'permission_denied');
  assert.equal(check(report, 'worker_settings').http_status, 403);
  assert.equal(calls.length, 1);
  assert.ok(!JSON.stringify(report).includes(PRIVATE_MARKER));
});

test('redirects are not followed and credentials cannot leave the official API', async () => {
  const state = fixture();
  state.overrides.set(`/workers/scripts/${WORKER}/settings`, () => new Response(null,
    { status: 302, headers: { location: `https://untrusted.example/${PRIVATE_MARKER}` } }));
  const { report, calls } = await audit(state);
  assert.equal(check(report, 'worker_settings').reason, 'redirect_refused');
  assert.equal(calls.length, 1);
  assert.ok(!JSON.stringify(report).includes('untrusted'));
});

test('fetch deadline also bounds an injected fetch that never resolves', async () => {
  const report = await inspectStudioConnection({ token: TOKEN, timeoutMs: 5, fetchImpl: () => new Promise(() => {}) });
  assert.equal(check(report, 'worker_settings').reason, 'timeout');
  assert.equal(report.status, 'unknown');
});

test('oversized and malformed API responses are classified without echoing their content', async () => {
  for (const response of [
    () => new Response(PRIVATE_MARKER.repeat(100), { headers: { 'content-type': 'application/json' } }),
    () => new Response(PRIVATE_MARKER, { headers: { 'content-type': 'application/json' } }),
  ]) {
    const state = fixture(); state.overrides.set(`/workers/scripts/${WORKER}/settings`, response);
    const { report } = await audit(state, { maxResponseBytes: 200 });
    assert.ok(['response_too_large', 'invalid_api_response'].includes(check(report, 'worker_settings').reason));
    assert.ok(!JSON.stringify(report).includes(PRIVATE_MARKER));
  }
});

test('disabled flags and actual caching enabled block readiness', async () => {
  const state = fixture(); state.env.CONTENT_MCP_ENABLED = 'false'; state.hyperdrive.caching.disabled = false;
  const { report } = await audit(state);
  assert.equal(report.status, 'blocked');
  assert.equal(check(report, 'connector_enabled').status, 'block');
  assert.equal(check(report, 'hyperdrive_cache').status, 'block');
});

test('original-console Hyperdrive reuse is detected without reading origin credentials', async () => {
  const state = fixture(); state.overrides.set('/workers/scripts/x-autoposter-console/settings', () => jsonResponse({
    bindings: [{ type: 'hyperdrive', name: 'HYPERDRIVE', id: HD }],
  }));
  const { report } = await audit(state);
  assert.equal(check(report, 'independent_hyperdrive').status, 'block');
});

test('Managed OAuth false and broad callbacks are blocked; absent API fields stay unknown', async () => {
  const state = fixture(); state.app.oauth_configuration.enabled = false;
  state.app.oauth_configuration.dynamic_client_registration.allowed_uris = ['https://client.example.com/*'];
  const { report } = await audit(state);
  assert.equal(check(report, 'managed_oauth').status, 'block');
  assert.equal(check(report, 'oauth_client_registration').status, 'block');
  delete state.app.oauth_configuration;
  const absent = (await audit(state)).report;
  assert.equal(check(absent, 'managed_oauth').status, 'unknown');
});

test('Access bypass, service-auth, broad email allowance and shared console host are rejected', async () => {
  for (const decision of ['bypass', 'non_identity']) {
    const state = fixture(); state.policies.push({ decision, include: [{ everyone: {} }] });
    assert.equal(check((await audit(state)).report, 'owner_policy').status, 'block');
  }
  const state = fixture(); state.policies[0].include.push({ email: { email: 'another@example.com' } });
  state.app.destinations.push({ type: 'public', uri: new URL(CONSOLE).hostname });
  const { report } = await audit(state);
  assert.equal(check(report, 'owner_policy').reason, 'allow_policy_not_owner_only');
  assert.equal(check(report, 'access_hostname').status, 'block');
});

test('owner-only Require is respected and unresolved group membership is not invented', async () => {
  const state = fixture(); state.policies[0].include = [{ everyone: {} }];
  state.policies[0].require = [{ email: { email: OWNER } }];
  assert.equal(check((await audit(state)).report, 'owner_policy').status, 'pass');
  state.policies[0].require = []; state.policies[0].include = [{ group: { id: 'unresolved' } }];
  assert.equal(check((await audit(state)).report, 'owner_policy').status, 'unknown');
});

test('pagination is bounded and incomplete policy inventory cannot pass', async () => {
  const state = fixture();
  state.overrides.set(`/access/apps/${APP}/policies`, url => jsonResponse(Array.from({ length: 100 }, () => state.policies[0]),
    { page: Number(url.searchParams.get('page')), total_pages: 4 }));
  const { report, calls } = await audit(state);
  assert.equal(check(report, 'access_inspection').reason, 'pagination_limit');
  assert.equal(check(report, 'owner_policy'), undefined);
  assert.equal(report.status, 'unknown');
  assert.equal(calls.filter(c => c.path.endsWith('/policies')).length, 3);
});

test('fallback uses one bounded, real candidate and takes the resource from its settings', async () => {
  const state = fixture(); state.preferredMissing = true; state.worker = 'x-content-workbench-mcp';
  state.scripts = [{ id: 'unrelated-worker' }, { id: state.worker }];
  state.env.CONTENT_MCP_RESOURCE = `https://${state.worker}.unit-tests.workers.dev/mcp`;
  state.app.destinations[0].uri = new URL(state.env.CONTENT_MCP_RESOURCE).hostname;
  const { report } = await audit(state);
  assert.equal(report.worker_name, state.worker);
  assert.equal(report.resource_url, state.env.CONTENT_MCP_RESOURCE);
  assert.equal(report.status, 'ready');
});

test('ambiguous or oversized worker inventory does not select a deployment or invent a URL', async () => {
  for (const scripts of [[{ id: 'x-studio-mcp' }, { id: 'x-workbench-mcp' }],
    Array.from({ length: 201 }, (_, i) => ({ id: `other-${i}` }))]) {
    const state = fixture(); state.preferredMissing = true; state.scripts = scripts;
    const { report, calls } = await audit(state);
    assert.equal(report.status, 'unknown');
    assert.equal(report.resource_url, null);
    assert.equal(calls.length, 2);
  }
});

test('unsafe URLs and unsupported authentication cannot turn into output URLs', async () => {
  const state = fixture(); state.env.CONTENT_MCP_RESOURCE = `https://user:${PRIVATE_MARKER}@mcp.example.com/mcp`;
  state.env.CONTENT_MCP_MANAGED_OAUTH_ISSUER = `https://issuer.example.com/?token=${PRIVATE_MARKER}`;
  const { report } = await audit(state);
  assert.equal(report.resource_url, null); assert.equal(report.oauth_issuer, null);
  assert.ok(!JSON.stringify(report).includes(PRIVATE_MARKER));
});

test('external JWT OAuth is reported as unverified without contacting the issuer', async () => {
  const state = fixture(); state.env.CONTENT_MCP_AUTH_MODE = 'jwt';
  state.env.CONTENT_MCP_ISSUER = 'https://issuer.example.com/';
  state.env.CONTENT_MCP_JWKS_URL = 'https://issuer.example.com/.well-known/jwks.json';
  state.env.CONTENT_MCP_AUDIENCE = RESOURCE;
  const { report, calls } = await audit(state);
  assert.equal(report.auth_mode, 'jwt');
  assert.equal(report.oauth_issuer, state.env.CONTENT_MCP_ISSUER);
  assert.equal(check(report, 'auth_configuration').status, 'pass');
  assert.equal(report.status, 'unknown');
  assert.ok(calls.every(c => !c.path.startsWith('/access/')));
});
