import test from 'node:test';
import assert from 'node:assert/strict';
import { constants } from 'node:fs';
import { mkdtemp, writeFile, readFile, link, symlink, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { ACCOUNT_ID, OWNER_EMAIL, APP_NAME, API_ORIGIN, MAX_RESPONSE_BYTES, MAX_LIST_PAGES,
  provisionAccess, outputLines, runCli } from '../scripts/provision-access.mjs';

// Every request is an in-memory Response. No live API or credential is used.
// Filesystem checks use temporary files. TLS tests restore their one non-secret flag.
const TOKEN = 'mock_cloudflare_token_only';
const BASE = `/client/v4/accounts/${ACCOUNT_ID}`;
const HOST = `${APP_NAME}.fixture.workers.dev`;
const AUD = 'mockapplicationaudience0123456789';
const uuid = value => `00000000-0000-0000-0000-${value.toString(16).padStart(12, '0')}`;
const app = overrides => ({ id: uuid(1), name: APP_NAME, type: 'self_hosted', domain: HOST, aud: AUD,
  session_duration: '1h', options_preflight_bypass: false, ...overrides });
const owner = overrides => ({ id: uuid(2), name: 'Owner only', decision: 'allow', session_duration: '1h',
  include: [{ email: { email: OWNER_EMAIL } }], exclude: [], require: [], ...overrides });
const json = (result, extra = {}, status = 200) => new Response(JSON.stringify({ success: true, errors: [], result, ...extra }), {
  status, headers: { 'Content-Type': 'application/json' },
});

function mock(options = {}) {
  const calls = [], posts = [];
  let apps = options.apps ?? [app()];
  const fetchImpl = async (raw, init) => {
    const url = new URL(raw);
    assert.equal(url.origin, API_ORIGIN);
    assert.ok(url.pathname.startsWith(BASE + '/'));
    assert.equal(init.headers.Authorization, 'Bearer ' + TOKEN);
    assert.equal(init.redirect, 'error');
    assert.ok(init.signal instanceof AbortSignal);
    assert.ok(['GET', 'POST'].includes(init.method));
    calls.push({ pathname: url.pathname, search: url.search, method: init.method, init });
    const custom = options.response?.(url, init, calls);
    if (custom !== undefined) return custom;
    if (url.pathname === BASE + '/workers/subdomain') return json({ subdomain: options.subdomain ?? 'fixture' });
    if (url.pathname === BASE + '/access/organizations') return json({ auth_domain: options.team ?? 'fixture.cloudflareaccess.com' });
    if (url.pathname === BASE + '/access/apps' && init.method === 'POST') {
      const body = JSON.parse(init.body); posts.push(body);
      apps = [app(options.createdApp)];
      return json({ id: apps[0].id, opaque_private_metadata: TOKEN });
    }
    if (url.pathname === BASE + '/access/apps' && init.method === 'GET') {
      const page = Number(url.searchParams.get('page'));
      assert.equal(url.searchParams.get('per_page'), '50');
      const chunk = options.chunk ?? 50;
      const records = apps.slice((page - 1) * chunk, page * chunk);
      return json(records, { result_info: { page, per_page: chunk, count: records.length, total_count: apps.length } });
    }
    if (url.pathname === BASE + '/access/apps/' + uuid(1)) return json(options.authoritativeApp ?? app(options.createdApp));
    if (url.pathname === BASE + '/access/apps/' + uuid(1) + '/policies') {
      const page = Number(url.searchParams.get('page'));
      const policies = options.policies ?? [owner()];
      return json(page === 1 ? policies : [], { result_info: { page, per_page: 50 } });
    }
    throw new Error('Unexpected mock path');
  };
  return { fetchImpl, calls, posts };
}
const provision = (fixture, options = {}) => provisionAccess({ token: TOKEN, fetchImpl: fixture.fetchImpl, ...options });
const writes = fixture => fixture.calls.filter(call => call.method !== 'GET');
const sandbox = async callback => {
  const directory = await mkdtemp(join(tmpdir(), 'x-access-provision-'));
  try { return await callback(directory); } finally { await rm(directory, { recursive: true, force: true }); }
};

test('existing exact app is reused only after authoritative app and policy reads', async () => {
  const fixture = mock();
  const result = await provision(fixture);
  assert.deepEqual(result, { access_app_id: uuid(1), policy_aud: AUD,
    team_domain: 'https://fixture.cloudflareaccess.com', console_origin: 'https://' + HOST });
  assert.equal(writes(fixture).length, 0);
  assert.equal(fixture.calls.length, 7);
  assert.equal(fixture.calls.at(-1).search, '?page=2&per_page=50');
});

test('creation is disabled by default, even when a token is supplied', async () => {
  const fixture = mock({ apps: [] });
  await assert.rejects(provision(fixture), { code: 'missing' });
  assert.equal(writes(fixture).length, 0);
});

test('--apply-equivalent creates one whole-host app with only the exact owner policy and verifies again', async () => {
  const fixture = mock({ apps: [] });
  const result = await provision(fixture, { allowCreate: true });
  assert.equal(result.policy_aud, AUD);
  assert.equal(fixture.posts.length, 1);
  assert.deepEqual(fixture.posts[0], { type: 'self_hosted', name: APP_NAME, domain: HOST,
    session_duration: '1h', options_preflight_bypass: false,
    policies: [{ name: 'Owner only', decision: 'allow', precedence: 1, session_duration: '1h',
      include: [{ email: { email: OWNER_EMAIL } }], exclude: [], require: [] }] });
  assert.equal(writes(fixture).length, 1);
  assert.ok(fixture.calls.some(call => call.pathname === BASE + '/access/apps/' + uuid(1)));
});

test('a changed policy after creation fails without overwriting or retrying', async () => {
  const fixture = mock({ apps: [], policies: [owner({ include: [{ everyone: {} }] })] });
  await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'policy' });
  assert.equal(writes(fixture).length, 1);
});

test('all app pages are read through an empty page, including short pages', async () => {
  const unrelated = Array.from({ length: 25 }, (_, index) => app({ id: uuid(index + 100), name: 'other-' + index, domain: 'other-' + index + '.example.com' }));
  const fixture = mock({ apps: [...unrelated, app()], chunk: 10 });
  await provision(fixture);
  const listCalls = fixture.calls.filter(call => call.pathname === BASE + '/access/apps');
  assert.deepEqual(listCalls.map(call => call.search), [1, 2, 3, 4].map(page => `?page=${page}&per_page=50`));
});

test('name, hostname, wildcard, subpath and later-page conflicts cannot create or alter an app', async t => {
  const cases = {
    duplicate: [app(), app({ id: uuid(3) })],
    name: [app({ domain: 'other.fixture.workers.dev' })],
    hostname: [app({ name: 'some other app' })],
    subpath: [app(), app({ id: uuid(3), name: 'path application', domain: HOST + '/api' })],
    wildcard: [app(), app({ id: uuid(3), name: 'wide application', domain: '*.fixture.workers.dev' })],
    destination: [app(), app({ id: uuid(3), name: 'destination application', domain: 'other.example.com', destinations: [{ type: 'public', uri: HOST + '/posts' }] })],
  };
  for (const [label, apps] of Object.entries(cases)) await t.test(label, async () => {
    const fixture = mock({ apps, chunk: 1 });
    await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'conflict' });
    assert.equal(writes(fixture).length, 0);
  });
});

test('pagination must not repeat IDs, misstate pages/totals or silently hit the cap', async t => {
  await t.test('repeated records', async () => {
    const fixture = mock({ response: url => url.pathname === BASE + '/access/apps' ? json([app()]) : undefined });
    await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'pagination' });
    assert.equal(writes(fixture).length, 0);
  });
  await t.test('incorrect page', async () => {
    const fixture = mock({ response: url => url.pathname === BASE + '/access/apps' ? json([], { result_info: { page: 2 } }) : undefined });
    await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'pagination' });
  });
  await t.test('incomplete total', async () => {
    const fixture = mock({ response: url => url.pathname === BASE + '/access/apps' ? json([], { result_info: { total_count: 1 } }) : undefined });
    await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'pagination' });
  });
  await t.test('page bound', async () => {
    const fixture = mock({ response: url => url.pathname === BASE + '/access/apps'
      ? json([app({ id: uuid(Number(url.searchParams.get('page')) + 100), name: 'unrelated', domain: 'other.example.com' })]) : undefined });
    await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'pagination' });
    assert.equal(fixture.calls.filter(call => call.pathname === BASE + '/access/apps').length, MAX_LIST_PAGES);
    assert.equal(writes(fixture).length, 0);
  });
});

test('absent or hostile subdomain and team domains never trigger registration or creation', async t => {
  for (const subdomain of ['', '*', '../evil', 'evil.example', '-invalid']) await t.test('subdomain ' + JSON.stringify(subdomain), async () => {
    const fixture = mock({ subdomain });
    await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'subdomain' });
    assert.equal(writes(fixture).length, 0);
  });
  for (const team of ['', 'http://fixture.cloudflareaccess.com', 'fixture.cloudflareaccess.com.evil.example',
    'https://name:password@fixture.cloudflareaccess.com', 'https://fixture.cloudflareaccess.com/path',
    'https://fixture.cloudflareaccess.com?token=secret', 'https://fixture.cloudflareaccess.com/#other', 'fixture\n.cloudflareaccess.com']) {
    await t.test('invalid organization origin ' + JSON.stringify(team), async () => {
      const fixture = mock({ team });
      await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'organization' });
      assert.equal(writes(fixture).length, 0);
    });
  }
  assert.equal((await provision(mock({ team: 'https://fixture.cloudflareaccess.com/' }))).team_domain, 'https://fixture.cloudflareaccess.com');
});

test('existing authoritative app settings cannot be weakened or silently updated', async t => {
  const cases = [app({ type: 'saas' }), app({ name: 'different' }), app({ domain: HOST + '/api' }), app({ session_duration: '24h' }),
    app({ options_preflight_bypass: true }), app({ allow_authenticate_via_warp: true }), app({ options_preflight_bypass: 'false' }),
    app({ self_hosted_domains: [HOST, 'other.example.com'] }), app({ destinations: [{ type: 'public', uri: HOST, overrides: [{ behavior: 'public', path_pattern: '/api/*' }] }] }),
    app({ destinations: [{ type: 'public', uri: HOST + '/api' }] }), app({ aud: 'not\naudience' })];
  for (const [index, authoritativeApp] of cases.entries()) await t.test('configuration ' + index, async () => {
    const fixture = mock({ authoritativeApp });
    await assert.rejects(provision(fixture, { allowCreate: true }), { code: 'app' });
    assert.equal(writes(fixture).length, 0);
  });
  await provision(mock({ authoritativeApp: app({ destinations: [{ type: 'public', uri: HOST, overrides: [] }], self_hosted_domains: [HOST] }) }));
});

test('authoritative policies reject extra allow/bypass and broad or ambiguous include rules', async t => {
  const cases = [[], [owner(), owner({ id: uuid(3), decision: 'bypass' })], [owner(), owner({ id: uuid(3) })],
    [owner({ decision: 'non_identity' })], [owner({ include: [{ everyone: {} }] })],
    [owner({ include: [{ email: { email: 'other@example.com' } }] })],
    [owner({ include: [{ email: { email: OWNER_EMAIL }, everyone: {} }] })],
    [owner({ include: [{ email: { email: OWNER_EMAIL } }, { email_domain: { domain: 'gmail.com' } }] })],
    [owner({ require: [{ everyone: {} }] })], [owner({ exclude: [{ email: { email: OWNER_EMAIL } }] })],
    [owner({ session_duration: '24h' })]];
  for (const [index, policies] of cases.entries()) await t.test('policy ' + index, async () => {
    const fixture = mock({ policies });
    await assert.rejects(provision(fixture), { code: 'policy' });
    assert.equal(writes(fixture).length, 0);
  });
});

test('403, non-JSON, failed envelope, redirected and oversized bodies cannot become success or expose details', async t => {
  const responses = [
    () => json({ token: TOKEN }, { success: false, errors: [{ message: TOKEN }] }, 403),
    () => new Response(TOKEN, { headers: { 'Content-Type': 'text/html' } }),
    () => json({}, { success: false, errors: [{ message: TOKEN }] }),
    () => Object.defineProperty(json({}), 'redirected', { value: true }),
    () => new Response('x'.repeat(MAX_RESPONSE_BYTES + 1), { headers: { 'Content-Type': 'application/json' } }),
  ];
  for (const [index, response] of responses.entries()) await t.test('response ' + index, async () => {
    const fixture = mock({ response });
    let out = '', err = '';
    assert.equal(await runCli({ argv: ['--apply'], env: { CLOUDFLARE_API_TOKEN: TOKEN }, fetchImpl: fixture.fetchImpl,
      stdout: text => { out += text; }, stderr: text => { err += text; } }), 1);
    assert.equal(out, ''); assert.doesNotMatch(err, new RegExp(TOKEN));
    assert.equal(writes(fixture).length, 0);
  });
});

test('network errors and timeouts are sanitized and never retried', async () => {
  let count = 0, out = '', err = '';
  const status = await runCli({ env: { CLOUDFLARE_API_TOKEN: TOKEN }, fetchImpl: async () => { count++; throw new Error(TOKEN); },
    stdout: text => { out += text; }, stderr: text => { err += text; } });
  assert.equal(status, 1); assert.equal(count, 1); assert.equal(out, ''); assert.doesNotMatch(err, new RegExp(TOKEN));
  let signal;
  await assert.rejects(provisionAccess({ token: TOKEN, timeoutMs: 5, fetchImpl: (_url, init) => { signal = init.signal; return new Promise(() => {}); } }), { code: 'timeout' });
  assert.equal(signal.aborted, true);
});

test('stdout and the existing GitHub Actions command file receive only four non-secret outputs', { skip: !constants.O_NOFOLLOW }, async () => {
  await sandbox(async directory => {
    const path = join(directory, 'output'); await writeFile(path, 'existing=value\n', { mode: 0o600 });
    const fixture = mock(); let stdout = '', stderr = '';
    const status = await runCli({ argv: [], env: { CLOUDFLARE_API_TOKEN: TOKEN, GITHUB_ACTIONS: 'true', GITHUB_OUTPUT: path }, fetchImpl: fixture.fetchImpl,
      stdout: value => { stdout += value; }, stderr: value => { stderr += value; } });
    assert.equal(status, 0); assert.equal(stderr, '');
    const expected = outputLines({ access_app_id: uuid(1), policy_aud: AUD,
      team_domain: 'https://fixture.cloudflareaccess.com', console_origin: 'https://' + HOST });
    assert.equal(stdout, expected); assert.equal(await readFile(path, 'utf8'), 'existing=value\n' + expected);
    assert.equal(stdout.trim().split('\n').length, 4);
    assert.doesNotMatch(stdout, new RegExp(TOKEN)); assert.doesNotMatch(stdout, /gmail|Authorization|policies/);
  });
});

test('invalid CLI arguments, credentials and output path stop before any request', async () => {
  for (const options of [{ argv: ['--account', 'other'] }, { env: { CLOUDFLARE_API_TOKEN: '' } },
    { env: { CLOUDFLARE_API_TOKEN: TOKEN + '\nextra' } }, { env: { CLOUDFLARE_API_TOKEN: TOKEN, GITHUB_ACTIONS: 'true', GITHUB_OUTPUT: '/mock/output\nINJECT=value' } },
    { env: { CLOUDFLARE_API_TOKEN: TOKEN, GITHUB_ACTIONS: 'true', GITHUB_OUTPUT: 'relative/path' } }]) {
    let calls = 0, stdout = '';
    assert.equal(await runCli({ argv: [], env: { CLOUDFLARE_API_TOKEN: TOKEN }, ...options,
      fetchImpl: async () => { calls++; throw new Error('must not request'); }, stdout: text => { stdout += text; }, stderr: () => {} }), 1);
    assert.equal(calls, 0); assert.equal(stdout, '');
  }
});

test('unsafe GitHub output contexts and paths are rejected before any API request', async t => {
  await sandbox(async directory => {
    const target = join(directory, 'target'); await writeFile(target, 'unchanged\n', { mode: 0o600 });
    const ordinary = join(directory, 'ordinary'); await writeFile(ordinary, 'unchanged\n', { mode: 0o600 });
    const soft = join(directory, 'soft'), hard = join(directory, 'hard'), missing = join(directory, 'missing');
    await symlink(target, soft); await link(target, hard);
    const cases = [
      { label: 'outside Actions', path: ordinary },
      { label: 'wrong Actions value', path: ordinary, actions: 'TRUE' },
      { label: 'symlink', path: soft, actions: 'true' },
      { label: 'hardlink', path: hard, actions: 'true' },
      { label: 'hardlink original', path: target, actions: 'true' },
      { label: 'missing file', path: missing, actions: 'true' },
      { label: 'directory', path: directory, actions: 'true' },
    ];
    for (const item of cases) await t.test(item.label, async () => {
      const fixture = mock(); let out = '', err = '';
      assert.equal(await runCli({ env: { CLOUDFLARE_API_TOKEN: TOKEN, GITHUB_OUTPUT: item.path, GITHUB_ACTIONS: item.actions }, fetchImpl: fixture.fetchImpl,
        stdout: value => { out += value; }, stderr: value => { err += value; } }), 1);
      assert.equal(fixture.calls.length, 0); assert.equal(out, '');
      assert.doesNotMatch(err, new RegExp(TOKEN)); assert.equal(err.includes(directory), false);
      assert.equal(await readFile(target, 'utf8'), 'unchanged\n');
      assert.equal(await readFile(ordinary, 'utf8'), 'unchanged\n');
    });
    await assert.rejects(readFile(missing), { code: 'ENOENT' });
  });
});

test('a hardlink introduced after output preparation is refused before writing', { skip: !constants.O_NOFOLLOW }, async () => {
  await sandbox(async directory => {
    const target = join(directory, 'output'); await writeFile(target, 'unchanged\n', { mode: 0o600 });
    const fixture = mock(); let out = '', err = '', linked = false;
    const fetchImpl = async (...args) => {
      if (!linked) { await link(target, join(directory, 'new-link')); linked = true; }
      return fixture.fetchImpl(...args);
    };
    assert.equal(await runCli({ env: { CLOUDFLARE_API_TOKEN: TOKEN, GITHUB_ACTIONS: 'true', GITHUB_OUTPUT: target }, fetchImpl,
      stdout: value => { out += value; }, stderr: value => { err += value; } }), 1);
    assert.ok(fixture.calls.length > 0); assert.equal(out, ''); assert.equal(await readFile(target, 'utf8'), 'unchanged\n');
    assert.equal(err.includes(directory), false); assert.doesNotMatch(err, new RegExp(TOKEN));
  });
});

test('both supplied and process TLS-disable flags prevent token transmission', async () => {
  for (const mode of ['supplied env', 'process env']) {
    const saved = process.env.NODE_TLS_REJECT_UNAUTHORIZED;
    try {
      if (mode === 'process env') process.env.NODE_TLS_REJECT_UNAUTHORIZED = '0';
      const env = { CLOUDFLARE_API_TOKEN: TOKEN, ...(mode === 'supplied env' ? { NODE_TLS_REJECT_UNAUTHORIZED: '0' } : {}) };
      const direct = mock(); await assert.rejects(provision(direct, { env }), { code: 'tls' });
      assert.equal(direct.calls.length, 0);
      const fixture = mock(); let out = '', err = '';
      assert.equal(await runCli({ env, fetchImpl: fixture.fetchImpl, stdout: value => { out += value; }, stderr: value => { err += value; } }), 1);
      assert.equal(fixture.calls.length, 0); assert.equal(out, ''); assert.match(err, /TLS certificate verification/);
      assert.doesNotMatch(err, new RegExp(TOKEN));
    } finally {
      if (saved === undefined) delete process.env.NODE_TLS_REJECT_UNAUTHORIZED;
      else process.env.NODE_TLS_REJECT_UNAUTHORIZED = saved;
    }
  }
});

test('TLS is checked again immediately before every request', async () => {
  const fixture = mock(); const env = {};
  const fetchImpl = async (...args) => { env.NODE_TLS_REJECT_UNAUTHORIZED = '0'; return fixture.fetchImpl(...args); };
  await assert.rejects(provisionAccess({ token: TOKEN, env, fetchImpl }), { code: 'tls' });
  assert.equal(fixture.calls.length, 1); assert.equal(writes(fixture).length, 0);
});
