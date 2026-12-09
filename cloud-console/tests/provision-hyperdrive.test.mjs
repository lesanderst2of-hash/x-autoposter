/* Provisioning tests use synthetic credentials and mocked fetch only. */
import assert from 'node:assert/strict';
import { mkdtemp, readFile, writeFile, rm, symlink, link } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { ACCOUNT_ID, CONFIG_NAME, ProvisionError, parseDatabaseOrigin, provisionHyperdrive, writeGithubOutput, main } from '../scripts/provision-hyperdrive.mjs';

const CF_TOKEN = 'fixture_cloudflare_unissued_' + 'a'.repeat(30);
const PASSWORD = 'fixture password/+@=';
const DATABASE_URL = 'postgresql://fixture_runtime.ytsnrwdmalcnsazczefk:' + encodeURIComponent(PASSWORD)
  + '@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres?sslmode=require';
const ENV = { CLOUDFLARE_API_TOKEN: CF_TOKEN, DATABASE_URL };
const ID = '1234567890abcdef1234567890abcdef';
const OTHER_ID = 'a'.repeat(32);
const origin = parseDatabaseOrigin(DATABASE_URL);
const config = () => ({ id: ID, name: CONFIG_NAME, origin: { ...origin, password: undefined }, caching: { disabled: true }, mtls: { sslmode: 'require' } });
const ok = (result, result_info) => Response.json({ success: true, result, ...(result_info ? { result_info } : {}) });
const base = `https://api.cloudflare.com/client/v4/accounts/${ACCOUNT_ID}/hyperdrive/configs`;

function mock(responses) {
  const calls = [];
  const fetcher = async (url, init) => {
    assert.equal(new URL(url).origin, 'https://api.cloudflare.com');
    assert.equal(init.redirect, 'error');
    assert.ok(init.signal instanceof AbortSignal);
    assert.equal(init.headers.Authorization, 'Bearer ' + CF_TOKEN);
    calls.push({ url, ...init });
    const next = responses[calls.length - 1];
    if (next instanceof Error) throw next;
    if (typeof next === 'function') return next(url, init);
    if (!next) throw new Error('unexpected fixture API call');
    return next;
  };
  return { fetcher, calls };
}
function capture() {
  let output = '';
  return { write: value => { output += value; }, get output() { return output; } };
}
async function expectCode(promise, code) {
  await assert.rejects(promise, error => {
    assert.ok(error instanceof ProvisionError);
    assert.equal(error.code, code);
    assert.equal(error.message, code);
    for (const privateValue of [CF_TOKEN, PASSWORD, DATABASE_URL, origin.host, origin.user]) assert.ok(!String(error).includes(privateValue));
    return true;
  });
}

test('parses only the existing project Session pooler and percent-decodes password in memory', () => {
  assert.equal(origin.host, 'aws-1-ap-northeast-1.pooler.supabase.com');
  assert.equal(origin.port, 5432);
  assert.equal(origin.database, 'postgres');
  assert.equal(origin.user, 'fixture_runtime.ytsnrwdmalcnsazczefk');
  assert.equal(origin.password, PASSWORD);
  assert.equal(origin.scheme, 'postgres');
});

test('invalid destination, port, ssl, query, project and owner role stop before any fetch', async () => {
  const invalid = [
    DATABASE_URL.replace(':5432/', ':6543/'), DATABASE_URL.replace('sslmode=require', 'sslmode=disable'),
    DATABASE_URL.replace('sslmode=require', 'sslmode=verify-full'), DATABASE_URL.replace('?sslmode=require', ''),
    DATABASE_URL + '&sslmode=require', DATABASE_URL + '&options=unsafe', DATABASE_URL + '#fragment',
    DATABASE_URL.replace('ytsnrwdmalcnsazczefk', 'wrongproject'),
    DATABASE_URL.replace('aws-1-ap-northeast-1.pooler.supabase.com', 'pooler.supabase.com.evil.example'),
    DATABASE_URL.replace('aws-1-ap-northeast-1.pooler.supabase.com', '127.0.0.1'),
    DATABASE_URL.replace('fixture_runtime.', 'postgres.'), DATABASE_URL.replace('fixture_runtime.', 'POSTGRES.'),
    DATABASE_URL.replace(encodeURIComponent(PASSWORD), '%0A'), DATABASE_URL + '\n',
    DATABASE_URL.replace('postgresql:', 'mysql:'), DATABASE_URL.replace('/postgres?', '/postgres/other?'),
  ];
  for (const value of invalid) {
    const fixture = mock([]);
    await assert.rejects(provisionHyperdrive({ ...ENV, DATABASE_URL: value }, { fetcher: fixture.fetcher, allowCreate: true }), ProvisionError);
    assert.equal(fixture.calls.length, 0);
  }
});

test('rejects absent/injected API tokens and TLS verification disabling without fetch', async () => {
  for (const token of ['', undefined, 'short', 'Bearer ' + CF_TOKEN, CF_TOKEN + '\n']) {
    const fixture = mock([]);
    await expectCode(provisionHyperdrive({ ...ENV, CLOUDFLARE_API_TOKEN: token }, { fetcher: fixture.fetcher }), 'cloudflare_token_invalid');
    assert.equal(fixture.calls.length, 0);
  }
  await expectCode(provisionHyperdrive({ ...ENV, NODE_TLS_REJECT_UNAUTHORIZED: '0' }, { fetcher: () => { throw new Error('must not fetch'); } }), 'insecure_tls_environment');
});

test('default verification does not create a missing config; allowCreate must be boolean', async () => {
  const fixture = mock([ok([])]);
  await expectCode(provisionHyperdrive(ENV, { fetcher: fixture.fetcher }), 'config_not_found');
  assert.deepEqual(fixture.calls.map(call => call.method), ['GET']);
  await expectCode(provisionHyperdrive(ENV, { fetcher: fixture.fetcher, allowCreate: 'true' }), 'arguments_not_supported');
  assert.equal(fixture.calls.length, 1);
});

test('explicit creation sends exact official schema once then verifies a fresh GET', async () => {
  const fixture = mock([ok([]), ok({ id: ID }), ok(config())]);
  const result = await provisionHyperdrive(ENV, { fetcher: fixture.fetcher, allowCreate: true });
  assert.deepEqual(result, { hyperdrive_id: ID, caching_enabled: false });
  assert.deepEqual(fixture.calls.map(call => call.method), ['GET', 'POST', 'GET']);
  assert.equal(fixture.calls[0].url, base + '?page=1&per_page=100');
  assert.equal(fixture.calls[1].url, base);
  assert.equal(fixture.calls[2].url, base + '/' + ID);
  assert.deepEqual(JSON.parse(fixture.calls[1].body), { name: CONFIG_NAME, origin, caching: { disabled: true }, mtls: { sslmode: 'require' } });
  assert.ok(fixture.calls.filter(call => call.method === 'GET').every(call => !Object.hasOwn(call, 'body')));
  for (const value of [CF_TOKEN, PASSWORD, DATABASE_URL, origin.host, origin.user]) assert.ok(!JSON.stringify(result).includes(value));
});

test('existing correct config is reused through GET only, never overwritten', async () => {
  const fixture = mock([ok([{ id: ID, name: CONFIG_NAME }]), ok(config())]);
  assert.deepEqual(await provisionHyperdrive(ENV, { fetcher: fixture.fetcher, allowCreate: true }), { hyperdrive_id: ID, caching_enabled: false });
  assert.deepEqual(fixture.calls.map(call => call.method), ['GET', 'GET']);
});

test('all origin fields and actual disabled cache/TLS are required before reuse', async () => {
  const variants = [
    { caching: { disabled: false } }, { mtls: undefined }, { mtls: { sslmode: 'disable' } },
    { origin: { ...origin, host: 'other.pooler.supabase.com' } },
    { origin: { ...origin, port: 6543 } }, { origin: { ...origin, user: 'postgres.ytsnrwdmalcnsazczefk' } },
    { origin: { ...origin, database: 'other' } }, { origin: { ...origin, scheme: 'mysql' } },
    { id: OTHER_ID }, { name: 'other' }, { integration: { provider: 'planetscale' } },
  ];
  for (const change of variants) {
    const fixture = mock([ok([{ id: ID, name: CONFIG_NAME }]), ok({ ...config(), ...change })]);
    await expectCode(provisionHyperdrive(ENV, { fetcher: fixture.fetcher, allowCreate: true }), 'existing_config_mismatch');
    assert.deepEqual(fixture.calls.map(call => call.method), ['GET', 'GET']);
  }
});

test('duplicate names and incomplete list metadata stop before POST', async () => {
  for (const response of [
    ok([{ id: ID, name: CONFIG_NAME }, { id: OTHER_ID, name: CONFIG_NAME }]),
    ok([], { page: 1, per_page: 100, count: 0, total_count: 1 }),
  ]) {
    const fixture = mock([response]);
    await assert.rejects(provisionHyperdrive(ENV, { fetcher: fixture.fetcher, allowCreate: true }), ProvisionError);
    assert.deepEqual(fixture.calls.map(call => call.method), ['GET']);
  }
});

test('list pagination finds an existing match on the next page without creation', async () => {
  const fixture = mock([
    ok([{ id: OTHER_ID, name: 'unrelated' }], { page: 1, per_page: 1, count: 1, total_count: 2 }),
    ok([{ id: ID, name: CONFIG_NAME }], { page: 2, per_page: 1, count: 1, total_count: 2 }), ok(config()),
  ]);
  assert.equal((await provisionHyperdrive(ENV, { fetcher: fixture.fetcher })).hyperdrive_id, ID);
  assert.equal(fixture.calls[1].url, base + '?page=2&per_page=100');
  assert.ok(fixture.calls.every(call => call.method === 'GET'));
});

test('POST failures and accepted-but-unconfirmed responses never trigger a retry', async () => {
  for (const response of [new Error(CF_TOKEN + DATABASE_URL), ok({ id: 'invalid/private' }),
    Response.json({ success: false, errors: [{ message: PASSWORD }] })]) {
    const fixture = mock([ok([]), response]);
    await expectCode(provisionHyperdrive(ENV, { fetcher: fixture.fetcher, allowCreate: true }), 'create_unconfirmed');
    assert.deepEqual(fixture.calls.map(call => call.method), ['GET', 'POST']);
  }
});

test('creation is not reported successful if GET verification fails', async () => {
  const fixture = mock([ok([]), ok({ id: ID }), ok({ ...config(), caching: { disabled: false } })]);
  await expectCode(provisionHyperdrive(ENV, { fetcher: fixture.fetcher, allowCreate: true }), 'created_config_unverified');
  assert.equal(fixture.calls.filter(call => call.method === 'POST').length, 1);
});

test('transport, HTTP, oversized bodies and API errors produce only fixed safe diagnostics', async () => {
  const badResponses = [
    new Error(CF_TOKEN + DATABASE_URL), new Response(PASSWORD + DATABASE_URL, { status: 403 }),
    Response.json({ success: false, errors: [{ message: CF_TOKEN + PASSWORD + DATABASE_URL }] }),
    new Response('not-json ' + PASSWORD, { headers: { 'Content-Type': 'application/json' } }),
    new Response('x'.repeat(513000) + PASSWORD, { headers: { 'Content-Type': 'application/json' } }),
  ];
  for (const bad of badResponses) {
    const fixture = mock([bad]), stdout = capture(), stderr = capture();
    assert.equal(await main({ env: ENV, args: [], fetcher: fixture.fetcher, stdout, stderr }), 1);
    assert.equal(stdout.output, '');
    assert.match(stderr.output, /^hyperdrive_provision_error=[a-z_]+\n$/);
    for (const value of [CF_TOKEN, PASSWORD, DATABASE_URL, origin.host, origin.user]) assert.ok(!stderr.output.includes(value));
  }
});

test('CLI requires --apply to create and never logs token or connection parameters', async () => {
  const fixture = mock([ok([]), ok({ id: ID }), ok(config())]), stdout = capture(), stderr = capture();
  assert.equal(await main({ env: ENV, args: ['--apply'], fetcher: fixture.fetcher, stdout, stderr }), 0);
  assert.deepEqual(JSON.parse(stdout.output), { hyperdrive_id: ID, caching_enabled: false });
  assert.equal(stderr.output, '');
  const wrong = mock([]), rejected = capture();
  assert.equal(await main({ env: ENV, args: ['--token', CF_TOKEN], fetcher: wrong.fetcher, stdout: capture(), stderr: rejected }), 1);
  assert.equal(wrong.calls.length, 0);
  assert.equal(rejected.output, 'hyperdrive_provision_error=arguments_not_supported\n');
});

test('GitHub output appends only fixed safe names to an existing regular file', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'hyperdrive-output-fixture-'));
  try {
    const path = join(directory, 'output'); await writeFile(path, 'previous=value\n');
    const fixture = mock([ok([{ id: ID, name: CONFIG_NAME }]), ok(config())]);
    assert.equal(await main({ env: { ...ENV, GITHUB_ACTIONS: 'true', GITHUB_OUTPUT: path }, args: [], fetcher: fixture.fetcher, stdout: capture(), stderr: capture() }), 0);
    assert.equal(await readFile(path, 'utf8'), `previous=value\nhyperdrive_id=${ID}\ncache_disabled=true\n`);
    await expectCode(writeGithubOutput({ hyperdrive_id: ID + '\nsecret=bad', caching_enabled: false }, path), 'github_output_invalid');
    await expectCode(writeGithubOutput({ hyperdrive_id: ID, caching_enabled: false }, 'relative-output'), 'github_output_invalid');
    assert.equal(await readFile(path, 'utf8'), `previous=value\nhyperdrive_id=${ID}\ncache_disabled=true\n`);
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test('output outside an Actions context stops before API calls', async () => {
  const fixture = mock([]), stderr = capture();
  assert.equal(await main({ env: { ...ENV, GITHUB_OUTPUT: '/private/tmp/not-opened' }, args: ['--apply'], fetcher: fixture.fetcher, stdout: capture(), stderr }), 1);
  assert.equal(fixture.calls.length, 0);
  assert.equal(stderr.output, 'hyperdrive_provision_error=github_output_invalid\n');
});

test('output refuses symlinks and hardlinks without changing their target', { skip: process.platform === 'win32' }, async () => {
  const directory = await mkdtemp(join(tmpdir(), 'hyperdrive-link-fixture-'));
  try {
    const target = join(directory, 'target'), symbolic = join(directory, 'symbolic'), hard = join(directory, 'hard');
    await writeFile(target, 'unchanged'); await symlink(target, symbolic);
    await expectCode(writeGithubOutput({ hyperdrive_id: ID, caching_enabled: false }, symbolic), 'github_output_invalid');
    await link(target, hard);
    await expectCode(writeGithubOutput({ hyperdrive_id: ID, caching_enabled: false }, hard), 'github_output_invalid');
    assert.equal(await readFile(target, 'utf8'), 'unchanged');
  } finally { await rm(directory, { recursive: true, force: true }); }
});
