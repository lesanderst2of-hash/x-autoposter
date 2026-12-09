import test from 'node:test';
import assert from 'node:assert/strict';
import { deploymentStatus } from '../deployment-status.mjs';
const now = Date.parse('2026-10-16T01:00:00Z');
const row = value => ({ created_at: '2026-10-16T01:00:00Z', message: JSON.stringify({ version: 1,
  repository: 'lesanderst2of-hash/x-', status: 'deployed', last_checked_at: '2026-10-16T00:59:00Z',
  online_sha: 'a'.repeat(40), latest_sha: 'b'.repeat(40), ...value }) });
test('main and online versions remain distinct with explicit times and rollback state', () => {
  const result = deploymentStatus(row({ status: 'rolled_back', rollback: 'succeeded', last_error: 'post_health_failed' }), now);
  assert.equal(result.online_sha, 'a'.repeat(40)); assert.equal(result.latest_sha, 'b'.repeat(40));
  assert.equal(result.rollback, 'succeeded'); assert.equal(result.stale, false);
});
test('absent, malformed, wrong-repository and stale reports never claim current deployment', () => {
  for (const value of [null, { message: '{' }, row({ repository: 'other/repo' })])
    assert.equal(deploymentStatus(value, now).status, 'unknown');
  assert.equal(deploymentStatus(row({ last_checked_at: '2026-10-16T00:30:00Z' }), now).stale, true);
  assert.equal(deploymentStatus(row({ last_checked_at: '2026-10-16T03:00:00Z' }), now).stale, true);
});
test('private fields, unsafe identities and raw failure prose cannot leave the API', () => {
  const result = deploymentStatus(row({ online_sha: '<script>private</script>', token: 'private-token',
    last_error: 'postgres://private-secret@host', credentials: 'private-key' }), now);
  assert.equal(result.online_sha, null); assert.equal(result.last_error, null);
  assert(!JSON.stringify(result).includes('private'));
});
