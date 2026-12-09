import test from 'node:test';
import assert from 'node:assert/strict';
import {fileURLToPath} from 'node:url';
import {resolve} from 'node:path';
import { Miniflare, convertV4MiniflareOptions } from 'miniflare';
import { validateDiagnosticEvent, diagnosticWindow, decodeCounter, eventKey, DIAGNOSTIC_LIMIT } from '../studio-diagnostic-core.mjs';

const ROOT=fileURLToPath(new URL('../',import.meta.url));
const event = { stage: 'tools_list', status: 'ok', method: 'post', protocol: '2025-11-25' };
function assertReply(actual, expected) { for (const [key, value] of Object.entries(expected)) assert.equal(actual[key], value); }
const iso = value => new Date(value).toISOString().replace('.000Z', 'Z');
function options(start = Math.floor(Date.now() / 1000) * 1000 - 1000, end = start + 1800000, inspect = false, reload = false) {
  return convertV4MiniflareOptions({ workers: [{ name: 'private-diagnostic', modules: [
    ...(inspect ? [{ type: 'ESModule', path: resolve(ROOT,'tests/fixtures/studio-diagnostic-inspection.mjs') }] : []),
    { type: 'ESModule', path: resolve(ROOT,'studio-diagnostic-collector.mjs') },
    { type: 'ESModule', path: resolve(ROOT,'studio-diagnostic-core.mjs') },
  ], modulesRoot: ROOT,
    compatibilityDate: '2026-10-06', durableObjects: { DIAGNOSTIC_COUNTERS: { className: inspect ? 'InspectionCounters' : 'DiagnosticCounters', useSQLite: true } },
    bindings: { DIAGNOSTIC_START_UTC: iso(start), DIAGNOSTIC_END_UTC: iso(end), ...(reload ? { LOCAL_TEST_RESTART: '1' } : {}) } }] });
}
async function instance(t, opts = options()) {
  const mf = new Miniflare(opts); t.after(() => mf.dispose());
  const ns = await mf.getDurableObjectNamespace('DIAGNOSTIC_COUNTERS');
  const stub = ns.get(ns.idFromName('sealed-mcp-diagnostic-window-v1'));
  return { mf, stub };
}
test('event exact allowlist copies only fixed non-sensitive enums', () => {
  assert.deepEqual(validateDiagnosticEvent(event), event);
  assert.notEqual(validateDiagnosticEvent(event), event);
  assert(Object.isFrozen(validateDiagnosticEvent(event)));
  assert.equal(decodeCounter(eventKey(event), 1).count, 1);
});
test('legacy protocol diagnostics use fixed labels without changing MCP support', () => {
  for (const protocol of ['2024-11-05', '2024-10-07']) assert.equal(validateDiagnosticEvent({ ...event, protocol }).protocol, protocol);
  assert.equal(validateDiagnosticEvent({ ...event, protocol: '2024-unknown-SECRET' }), null);
});
for (const key of ['headers', 'authorization', 'token', 'cookie', 'error', 'body', 'identity', 'url', 'email', 'clientInfo', '_meta']) test('rejects additional sensitive field: ' + key, () => {
  assert.equal(validateDiagnosticEvent({ ...event, [key]: 'SECRET_VALUE_MUST_NEVER_BE_SAVED' }), null);
});
for (const key of Object.keys(event)) test('rejects arbitrary string in ' + key, () => {
  assert.equal(validateDiagnosticEvent({ ...event, [key]: 'SECRET_VALUE_MUST_NEVER_BE_SAVED' }), null);
  const missing = { ...event }; delete missing[key]; assert.equal(validateDiagnosticEvent(missing), null);
});
test('rejects unknown prototypes, accessors and symbol keys without invoking getter', () => {
  let invoked = false;
  assert.equal(validateDiagnosticEvent(Object.create(event)), null);
  assert.equal(validateDiagnosticEvent(Object.defineProperty({ ...event }, 'stage', { get() { invoked = true; return 'auth'; } })), null);
  assert.equal(invoked, false);
  assert.equal(validateDiagnosticEvent({ ...event, [Symbol('secret')]: 'secret' }), null);
  assert.equal(validateDiagnosticEvent(new Request('https://example.com')), null);
  assert.equal(validateDiagnosticEvent(null), null);
});
test('window requires exact valid UTC timestamps and a non-extensible maximum 30 minutes', () => {
  assert(diagnosticWindow({ DIAGNOSTIC_START_UTC: '2026-10-25T13:00:00Z', DIAGNOSTIC_END_UTC: '2026-10-25T13:30:00Z' }));
  for (const [start, end] of [['2026-10-25T13:00:00Z', '2026-10-25T13:30:01Z'], ['2026-10-25T13:00:00Z', '2026-10-25T13:00:00Z'], ['2026-02-30T13:00:00Z', '2026-02-30T13:10:00Z'], ['2026-10-25T13:00:00+00:00', '2026-10-25T13:10:00Z']]) assert.equal(diagnosticWindow({ DIAGNOSTIC_START_UTC: start, DIAGNOSTIC_END_UTC: end }), null);
});
test('private Worker has no HTTP reader/writer', async t => {
  const { mf } = await instance(t);
  for (const method of ['GET', 'POST', 'PUT', 'DELETE']) {
    const response = await mf.dispatchFetch('https://unrouted.invalid/read', { method });
    assert.equal(response.status, 404); assert.equal(await response.text(), '');
  }
});
test('real SQLite DO records fixed aggregates and rejects arbitrary fields', async t => {
  const { stub } = await instance(t);
  assertReply(await stub.record({ ...event, authorization: 'SECRET_VALUE_MUST_NEVER_BE_SAVED' }), { accepted: false, state: 'invalid_event' });
  assertReply(await stub.record(event), { accepted: true, state: 'active' });
  assertReply(await stub.record(event), { accepted: true, state: 'active' });
  const result = await stub.read();
  assert.equal(result.accepted, 2); assert.equal(result.counters.length, 1);
  assertReply(result.counters[0], { ...event, count: 2 });
});
test('time rejection counters persist only the exact finite category names', async t => {
  const { stub } = await instance(t);
  const statuses=['auth_exp_invalid','auth_expired','auth_iat_invalid','auth_iat_future','auth_interval_rejected','auth_lifetime_rejected','auth_nbf_invalid','auth_nbf_future'];
  for(const status of statuses)assert.equal((await stub.record({...event,stage:'auth',status})).accepted,true);
  assert.equal((await stub.record({...event,stage:'auth',status:'auth_exp_123456789_SECRET'})).accepted,false);
  const summary=await stub.read();assert.equal(summary.accepted,statuses.length);
  assert.deepEqual(summary.counters.map(row=>row.status).sort(),statuses.sort());
  for(const row of summary.counters)assert.deepEqual(Object.keys(row).sort(),['count','method','protocol','stage','status']);
});
test('concurrent RPC calls never exceed total accepted cap of 64', async t => {
  const { stub } = await instance(t);
  const results = await Promise.all(Array.from({ length: 80 }, () => stub.record(event)));
  assert.equal(results.filter(x => x.accepted).length, DIAGNOSTIC_LIMIT);
  assert.equal(results.filter(x => x.state === 'limit_reached').length, 16);
  const result = await stub.read(); assert.equal(result.accepted, 64); assert.equal(result.counters[0].count, 64);
});
test('future windows cannot collect', async t => {
  const start = Math.floor(Date.now() / 1000) * 1000 + 60000;
  const { stub } = await instance(t, options(start, start + 60000));
  assertReply(await stub.record(event), { accepted: false, state: 'pending' });
  assert.equal((await stub.read()).state, 'pending');
});
test('expired window purges all counters and refuses future collection', async t => {
  const start = Math.floor(Date.now() / 1000) * 1000 - 10000;
  const { stub } = await instance(t, options(start, start + 5000));
  assertReply(await stub.record(event), { accepted: false, state: 'expired' });
  const result = await stub.read(); assert.equal(result.state, 'expired'); assert.equal(result.accepted, 0); assert.equal(result.counters.length, 0);
});
test('sealed window cannot be extended by changing config', async t => {
  const start = Math.floor(Date.now() / 1000) * 1000 - 1000;
  const opts = options(start, start + 60000);
  const { mf, stub } = await instance(t, opts);
  assert.equal((await stub.record(event)).accepted, true);
  await mf.setOptions(options(start, start + 120000));
  const ns = await mf.getDurableObjectNamespace('DIAGNOSTIC_COUNTERS');
  const updated = ns.get(ns.idFromName('sealed-mcp-diagnostic-window-v1'));
  assertReply(await updated.record(event), { accepted: false, state: 'window_mismatch' });
});
test('helper methods cannot be invoked over either private RPC surface', async t => {
  const { mf, stub } = await instance(t);
  const worker = await mf.getWorker('private-diagnostic');
  for (const name of ['stub', 'window', 'purge']) {
    await assert.rejects(async () => { await worker[name](); });
    await assert.rejects(async () => { await stub[name](); });
  }
});
test('accepted cap and sealed window survive a runtime binding refresh', async t => {
  const start = Math.floor(Date.now() / 1000) * 1000 - 1000, end = start + 60000;
  const { mf, stub } = await instance(t, options(start, end));
  await Promise.all(Array.from({ length: 64 }, () => stub.record(event)));
  await mf.setOptions(options(start, end, false, true));
  const ns = await mf.getDurableObjectNamespace('DIAGNOSTIC_COUNTERS');
  const fresh = ns.get(ns.idFromName('sealed-mcp-diagnostic-window-v1'));
  assert.equal((await fresh.read()).accepted, 64);
  assertReply(await fresh.record(event), { accepted: false, state: 'limit_reached' });
});
test('alarm removes stored aggregates, closes the seal and cannot be reopened', async t => {
  const start = Math.floor(Date.now() / 1000) * 1000 - 1000, end = start + 4000;
  const { mf, stub } = await instance(t, options(start, end, true));
  assert.equal((await stub.record(event)).accepted, true);
  const before = await stub.inspectForTest();
  assert.equal(before.alarm, end); assert.equal(before.data.accepted, 1);
  // No invocation after the deadline until storage inspection: the real alarm
  // must do the purge, rather than read() making the result merely look empty.
  await new Promise(resolve => setTimeout(resolve, Math.max(0, end - Date.now()) + 400));
  const after = await stub.inspectForTest();
  assert.equal(after.data, null); assert.equal(after.seal.closed, true); assert.equal(after.alarm, null);
  assertReply(await stub.record(event), { accepted: false, state: 'expired' });
  await mf.setOptions(options(start, end + 60000, true));
  const ns = await mf.getDurableObjectNamespace('DIAGNOSTIC_COUNTERS');
  const changed = ns.get(ns.idFromName('sealed-mcp-diagnostic-window-v1'));
  assertReply(await changed.record(event), { accepted: false, state: 'window_mismatch' });
  assert.equal((await changed.inspectForTest()).data, null);
});
test('collector stores only enum fields after invalid secret-shaped events', async t => {
  const start = Math.floor(Date.now() / 1000) * 1000 - 1000;
  const { stub } = await instance(t, options(start, start + 60000, true));
  for (const value of [{ ...event, token: 'SECRET' }, { ...event, status: 'Bearer SECRET' }]) {
    assertReply(await stub.record(value), { accepted: false, state: 'invalid_event' });
  }
  assert.equal((await stub.inspectForTest()).data, null);
  assert.equal((await stub.record({ ...event, stage: 'auth', status: 'auth_format_rejected' })).accepted, true);
  const stored = (await stub.inspectForTest()).data;
  assert.equal(stored.accepted, 1);
  const summary = await stub.read(); assert.equal(summary.counters[0].status, 'auth_format_rejected');
});
