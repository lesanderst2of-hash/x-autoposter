/* Anonymous verification uses in-memory mock Responses only. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { verifyAnonymous, main, VerificationError } from '../scripts/verify-anonymous.mjs';

const env = { console_origin: 'https://x-autoposter-console.fixture.workers.dev', team_domain: 'https://fixture.cloudflareaccess.com' };
const login = env.team_domain + '/cdn-cgi/access/login/x-autoposter-console.fixture.workers.dev?kid=opaque-private-value&redirect_url=%2Findex.html';
function mock(target = login, status = 302) {
  const calls = []; let cancelled = 0;
  const fetcher = async (url, options) => {
    calls.push({ url, options });
    return { status, redirected: false, headers: { get: name => name.toLowerCase() === 'location' ? target : null },
      body: { cancel: async () => { cancelled++; } },
      text: () => { throw new Error('must not read body'); }, json: () => { throw new Error('must not read body'); } };
  };
  return { calls, fetcher, get cancelled() { return cancelled; } };
}
const capture = () => { let value = ''; return { write: text => { value += text; }, get value() { return value; } }; };
const once = { maxAttempts: 1 };
function clock() {
  let milliseconds = 0; const waits = [];
  return { now: () => milliseconds, wait: async duration => { waits.push(duration); milliseconds += duration; },
    advance: duration => { milliseconds += duration; }, waits, get milliseconds() { return milliseconds; } };
}
const observations = value => value.trim().split('\n').filter(line => line.startsWith('anonymous_verification_check=')).map(line => JSON.parse(line.slice('anonymous_verification_check='.length)));

test('all nine private routes require same configured Access login redirect with no credentials or follow', async () => {
  for (const status of [302, 303]) {
    const fixture = mock(login, status);
    const result = await verifyAnonymous({ ...env, CLOUDFLARE_API_TOKEN: 'must-not-send', DATABASE_URL: 'must-not-send' }, { fetcher: fixture.fetcher });
    assert.deepEqual(result, { console_origin: env.console_origin, protected: true });
    assert.deepEqual(fixture.calls.map(c => c.url), ['/api/overview', '/index.html', '/app.js', '/analytics', '/analytics.js', '/analytics.css', '/api/analytics', '/api/analytics/import', '/api/analytics/strategy'].map(p => env.console_origin + p));
    assert.equal(fixture.cancelled, 9);
    for (const { options } of fixture.calls) {
      assert.equal(options.method, 'GET'); assert.equal(options.redirect, 'manual'); assert.equal(options.credentials, 'omit'); assert.equal(options.cache, 'no-store');
      assert.equal(options.headers.Accept, 'text/html'); assert.ok(options.signal instanceof AbortSignal);
      assert.equal(options.headers.Authorization, undefined); assert.equal(options.headers.Cookie, undefined); assert.equal(options.body, undefined);
      assert(!JSON.stringify(options).includes('must-not-send'));
    }
  }
});
test('wrong destinations, insecure schemes, unrelated app paths, private redirects and missing gateway stop', async () => {
  const targets = ['https://evil.test/cdn-cgi/access/login/x-autoposter-console.fixture.workers.dev',
    'https://fixture.cloudflareaccess.com.evil.test/cdn-cgi/access/login/x-autoposter-console.fixture.workers.dev',
    login.replace('https:', 'http:'), login.replace('fixture.cloudflareaccess.com/', 'user:private@fixture.cloudflareaccess.com/'),
    env.team_domain + '/cdn-cgi/access/login/other.example.org', env.team_domain + '/login',
    env.team_domain + '/cdn-cgi/access/login/', '/cdn-cgi/access/login/example', login + '#private', login + '\nsecret'];
  for (const target of targets) {
    const fixture = mock(target);
    await assert.rejects(verifyAnonymous(env, { fetcher: fixture.fetcher }), error => error instanceof VerificationError && error.code === 'gateway_not_verified');
    assert.equal(fixture.calls.length, 1);
  }
});
test('direct Worker or unexpected status never masquerades as Access gateway protection', async () => {
  for (const status of [200, 204, 301, 307, 308, 401, 403, 404, 500]) {
    const fixture = mock(login, status);
    await assert.rejects(verifyAnonymous(env, { fetcher: fixture.fetcher, ...once }), { code: 'gateway_not_verified' });
    assert.equal(fixture.calls.length, 1); assert.equal(fixture.cancelled, 1);
  }
  await assert.rejects(verifyAnonymous(env, { fetcher: async () => ({ status: 302, redirected: true }) }), { code: 'gateway_not_verified' });
});
test('invalid configuration and disabled TLS refuse before fetching', async () => {
  const patches = [{ console_origin: 'https://evil.test' }, { console_origin: env.console_origin + '/' },
    { console_origin: env.console_origin + '?token=secret' }, { console_origin: 'https://x-autoposter-console.*.workers.dev' },
    { team_domain: 'https://evil.test' }, { team_domain: env.team_domain + '/path' }, { team_domain: env.team_domain + '#private' },
    { team_domain: 'https://fixture.cloudflareaccess.com@evil.test' }, { NODE_TLS_REJECT_UNAUTHORIZED: '0' }];
  for (const patch of patches) {
    let called = false;
    await assert.rejects(verifyAnonymous({ ...env, ...patch }, { fetcher: async () => { called = true; } }), VerificationError);
    assert.equal(called, false);
  }
});
test('a later unprotected route rejects the deployment instead of accepting a partial success', async () => {
  let requests = 0;
  await assert.rejects(verifyAnonymous(env, { fetcher: async () => {
    requests++; return new Response('private-body-must-not-be-read', { status: requests === 2 ? 200 : 302, headers: { Location: login } });
  }, ...once }), { code: 'gateway_not_verified' });
  assert.equal(requests, 2);
});
test('individual transport exceptions and timeouts remain sanitized', async () => {
  let count = 0;
  await assert.rejects(verifyAnonymous(env, { ...once, fetcher: async () => { count++; throw new Error(login + 'private-token-value'); } }), { code: 'request_failed' });
  assert.equal(count, 1);
  let signal;
  await assert.rejects(verifyAnonymous(env, { ...once, timeoutMs: 5, fetcher: (_url, options) => { signal = options.signal; return new Promise(() => {}); } }), { code: 'request_failed' });
  assert.equal(signal.aborted, true);
});
test('CLI prints only public console origin and verified flag; errors never echo Location, body or environment', async () => {
  const good = mock(), stdout = capture(), stderr = capture();
  assert.equal(await main({ env, fetcher: good.fetcher, stdout, stderr }), 0);
  assert.deepEqual(JSON.parse(stdout.value), { console_origin: env.console_origin, protected: true });
  assert.equal(observations(stderr.value).length, 9);
  for (const observed of observations(stderr.value)) {
    assert.deepEqual(Object.keys(observed), ['path', 'status', 'location_origin', 'location_path']);
    assert.equal(observed.status, 302); assert.equal(observed.location_origin, env.team_domain);
    assert.equal(observed.location_path, '/cdn-cgi/access/login/x-autoposter-console.fixture.workers.dev');
  }
  assert(!stderr.value.includes('opaque-private-value')); assert(!stderr.value.includes('redirect_url'));
  for (const fixture of [mock('https://evil.test/?private_token=secret', 302), mock(login, 200)]) {
    const out = capture(), err = capture(); assert.equal(await main({ env, fetcher: fixture.fetcher, stdout: out, stderr: err, verificationOptions: once }), 1);
    assert.equal(out.value, ''); assert(err.value.endsWith('anonymous_verification_error=gateway_not_verified\n'));
    assert(!err.value.includes('secret')); assert(!err.value.includes('private_token')); assert(!err.value.includes('opaque-private-value'));
  }
});

test('edge propagation can retry up to five times while all nine routes must pass together', async () => {
  const fixture = mock(), timing = clock(), checks = [];
  const fetcher = async (...args) => {
    const response = await fixture.fetcher(...args);
    if (fixture.calls.length <= 2) response.status = 403;
    return response;
  };
  const result = await verifyAnonymous(env, { fetcher, now: timing.now, wait: timing.wait, diagnostic: value => checks.push(value) });
  assert.equal(result.protected, true); assert.equal(fixture.calls.length, 11); assert.equal(fixture.cancelled, 11);
  assert.deepEqual(timing.waits, [5000, 5000]);
  assert.deepEqual(checks.map(check => check.status), [403, 403, ...Array(9).fill(302)]);
  assert.deepEqual(fixture.calls.slice(-9).map(call => new URL(call.url).pathname), ['/api/overview', '/index.html', '/app.js', '/analytics', '/analytics.js', '/analytics.css', '/api/analytics', '/api/analytics/import', '/api/analytics/strategy']);
});

test('persistent unprotected responses remain a failure after exactly five bounded attempts', async () => {
  const fixture = mock(login, 200), timing = clock();
  await assert.rejects(verifyAnonymous(env, { fetcher: fixture.fetcher, now: timing.now, wait: timing.wait }), { code: 'gateway_not_verified' });
  assert.equal(fixture.calls.length, 5); assert.equal(fixture.cancelled, 5);
  assert.deepEqual(timing.waits, [5000, 5000, 5000, 5000]); assert.equal(timing.milliseconds, 20000);
});

test('a retry starts from the first route instead of retaining earlier partial success', async () => {
  const fixture = mock(), timing = clock();
  const fetcher = async (...args) => {
    const response = await fixture.fetcher(...args);
    if (fixture.calls.length === 2) response.status = 401;
    return response;
  };
  assert.equal((await verifyAnonymous(env, { fetcher, now: timing.now, wait: timing.wait })).protected, true);
  assert.deepEqual(fixture.calls.map(call => new URL(call.url).pathname), ['/api/overview', '/index.html', ...['/api/overview', '/index.html', '/app.js', '/analytics', '/analytics.js', '/analytics.css', '/api/analytics', '/api/analytics/import', '/api/analytics/strategy']]);
  assert.deepEqual(timing.waits, [5000]);
});

test('wrong Access domains and paths fail immediately and never gain acceptance through retries', async () => {
  for (const target of [login.replace('fixture.cloudflareaccess.com', 'evil.example.com'), env.team_domain + '/login']) {
    const fixture = mock(target), timing = clock();
    await assert.rejects(verifyAnonymous(env, { fetcher: fixture.fetcher, now: timing.now, wait: timing.wait }), { code: 'gateway_not_verified' });
    assert.equal(fixture.calls.length, 1); assert.deepEqual(timing.waits, []);
  }
});

test('the total deadline stops retries without adding another request', async () => {
  const fixture = mock(login, 403), timing = clock();
  const fetcher = async (...args) => { timing.advance(1000); return fixture.fetcher(...args); };
  await assert.rejects(verifyAnonymous(env, { fetcher, totalTimeoutMs: 12000, now: timing.now, wait: timing.wait }), { code: 'gateway_not_verified' });
  assert.equal(fixture.calls.length, 2); assert.deepEqual(timing.waits, [5000, 5000]); assert.equal(timing.milliseconds, 12000);
});

test('a stalled request is also clamped by the total verification budget', async () => {
  let calls = 0, signal;
  await assert.rejects(verifyAnonymous(env, { totalTimeoutMs: 10, fetcher: (_url, options) => { calls++; signal = options.signal; return new Promise(() => {}); } }), { code: 'request_failed' });
  assert.equal(calls, 1); assert.equal(signal.aborted, true);
});

test('diagnostics never echo query values, fragments, userinfo, opaque paths, headers or response bodies', async () => {
  for (const target of [login + '#private-fragment', 'https://user:private-password@fixture.cloudflareaccess.com/private-path',
    'https://evil.example.com/private-token-value?token=private-query#private-fragment']) {
    const fixture = mock(target), out = capture(), err = capture();
    assert.equal(await main({ env, fetcher: fixture.fetcher, stdout: out, stderr: err, verificationOptions: once }), 1);
    assert.equal(out.value, ''); assert.equal(observations(err.value).length, 1);
    for (const privateValue of ['opaque-private-value', 'private-password', 'private-token-value', 'private-query', 'private-fragment', 'redirect_url']) assert(!err.value.includes(privateValue));
  }
});

test('retry and deadline options cannot exceed the fixed deployment bounds', async () => {
  for (const options of [{ maxAttempts: 6 }, { maxAttempts: 0 }, { retryDelayMs: 5001 }, { retryDelayMs: -1 }, { totalTimeoutMs: 30001 }, { totalTimeoutMs: 0 }]) {
    let calls = 0;
    await assert.rejects(verifyAnonymous(env, { ...options, fetcher: async () => { calls++; } }), { code: 'invalid_arguments' });
    assert.equal(calls, 0);
  }
});
test('arguments cannot change the target or trigger an alternate operation', async () => {
  const fixture = mock(), stdout = capture(), stderr = capture();
  assert.equal(await main({ env, args: ['--url', 'https://evil.test'], fetcher: fixture.fetcher, stdout, stderr }), 1);
  assert.equal(fixture.calls.length, 0); assert.equal(stdout.value, ''); assert.equal(stderr.value, 'anonymous_verification_error=invalid_arguments\n');
});
