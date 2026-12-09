import test from 'node:test';
import assert from 'node:assert/strict';
import { probeStudioConnection, runCLI } from '../scripts/verify-studio-connection.mjs';

const resource = 'https://studio.example.com/mcp';
const issuer = 'https://owner.cloudflareaccess.com';
const rootPath = '/.well-known/oauth-protected-resource';
const pathMetadata = rootPath + '/mcp';
const cloudflarePath = '/.well-known/cloudflare-access-protected-resource/';
const metadata = extra => ({ resource, authorization_servers: [issuer], bearer_methods_supported: ['header'], ...extra });
const json = (value, status = 200, headers = {}) => Response.json(value, { status, headers });
const challenge = (path = pathMetadata) => json({ error: 'authorization_required' }, 401, {
  'WWW-Authenticate': `Bearer resource_metadata="https://studio.example.com${path}", scope="studio:read"`,
});
function fixture(overrides = {}) {
  const calls = [];
  const fetcher = async (url, init) => {
    calls.push({ url, init });
    const path = new URL(url).pathname;
    const custom = overrides[path];
    if (custom) return custom(url, init);
    return path === '/mcp' ? challenge() : json(metadata());
  };
  return { calls, fetcher };
}

test('matching anonymous metadata and 401 challenge are ready only for discovery, never ChatGPT', async () => {
  const { calls, fetcher } = fixture();
  const result = await probeStudioConnection({ resourceUrl: resource, expectedIssuer: issuer, fetcher });
  assert.equal(result.status, 'ready');
  assert.equal(result.scope, 'anonymous_oauth_discovery_only');
  assert.equal(result.chatgpt_connection, 'unverified');
  assert.equal(result.authenticated, false);
  assert.equal(result.tools_list, 'not_attempted');
  assert.equal(result.business_operations, 'not_attempted');
  assert.equal(result.checks.discovery.status, 'ready');
  assert.equal(result.checks.auth_challenge.status, 'ready');
  assert.equal(result.checks.issuer.expected_issuer_match, true);
  assert.equal(result.checks.issuer.authorization_server_metadata, 'not_fetched');
  assert.equal(calls.length, 3);
  assert.deepEqual(calls.map(call => new URL(call.url).pathname).sort(), ['/mcp', rootPath, pathMetadata].sort());
  for (const { init } of calls) {
    assert.equal(init.redirect, 'manual');
    assert.equal(init.credentials, 'omit');
    const headers = new Headers(init.headers);
    for (const header of ['Authorization', 'Cookie', 'Cf-Access-Jwt-Assertion', 'Cf-Access-Client-Secret']) assert.equal(headers.has(header), false);
  }
  const initialize = calls.find(call => call.init.method === 'POST');
  assert.equal(initialize.init.headers.Accept, 'application/json, text/event-stream');
  assert.equal(JSON.parse(initialize.init.body).method, 'initialize');
});

test('root metadata path works when the endpoint-specific path is absent', async () => {
  const { fetcher } = fixture({ [pathMetadata]: () => json({ error: 'not_found' }, 404), '/mcp': () => challenge(rootPath) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.status, 'ready');
  assert.equal(result.checks.auth_challenge.resource_metadata_path, rootPath);
});

test('a correct 401 challenge does not require parsing or disclosing the error body', async () => {
  let cancelled = false;
  const { fetcher } = fixture({ '/mcp': () => new Response(new ReadableStream({ cancel() { cancelled = true; } }), {
    status: 401, headers: { 'Content-Type': 'application/json',
      'WWW-Authenticate': `Bearer resource_metadata="https://studio.example.com${pathMetadata}"` },
  }) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher, timeoutMs: 100 });
  assert.equal(result.status, 'ready');
  assert.equal(cancelled, true);
});

test('HTML 302 is a browser redirect, is never followed, and never logs its body or location', async () => {
  const secret = 'not-a-real-secret-private-login-state';
  const { fetcher, calls } = fixture({ '/mcp': () => new Response(`<html>${secret}</html>`, {
    status: 302, headers: { 'Content-Type': 'text/html', Location: `https://other.example.com/login?token=${secret}` },
  }) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.status, 'blocked');
  assert.equal(result.checks.auth_challenge.reason, 'browser_redirect_not_followed');
  assert.equal(calls.length, 3);
  assert.equal(JSON.stringify(result).includes(secret), false);
  assert.equal(JSON.stringify(result).includes('other.example.com'), false);
});

test('503 configuration errors report an observed blocker without exposing arbitrary response fields', async () => {
  const { fetcher } = fixture({ '/mcp': () => json({ error: 'connector_not_configured', token: 'do-not-log' }, 503) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.status, 'blocked');
  assert.equal(result.checks.auth_challenge.reason, 'connector_not_configured');
  assert.equal(result.checks.auth_challenge.http_status, 503);
  assert.equal(JSON.stringify(result).includes('do-not-log'), false);
});

test('resource mismatches are blocked even when the alternative document looks correct', async () => {
  const { fetcher } = fixture({ [pathMetadata]: () => json(metadata({ resource: 'https://wrong.example.com/mcp' })) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.status, 'blocked');
  assert.equal(result.checks.discovery.documents[0].reason, 'resource_mismatch');
  assert.equal(JSON.stringify(result).includes('wrong.example.com'), false);
});

test('selected issuer mismatch is blocked while an unused document cannot veto the selected issuer', async () => {
  const first = await probeStudioConnection({ resourceUrl: resource, expectedIssuer: 'https://different.example.com', fetcher: fixture().fetcher });
  assert.equal(first.status, 'blocked');
  assert.equal(first.checks.discovery.documents[0].reason, 'issuer_mismatch');
  assert.equal(first.checks.issuer.expected_issuer_match, false);
  const { fetcher } = fixture({ [rootPath]: () => json(metadata({ authorization_servers: ['https://different.example.com'] })) });
  const second = await probeStudioConnection({ resourceUrl: resource, expectedIssuer: issuer, fetcher });
  assert.equal(second.status, 'ready');
  assert.equal(second.checks.issuer.expected_issuer_match, true);
  assert.equal(second.checks.discovery.documents[1].reason, 'issuer_mismatch');
  assert.equal(second.checks.discovery.documents[1].used_for_readiness, false);
});

test('unused root metadata may describe the origin without blocking the selected MCP resource', async () => {
  const { fetcher } = fixture({ [rootPath]: () => json(metadata({ resource: 'https://studio.example.com' })) });
  const result = await probeStudioConnection({ resourceUrl: resource, expectedIssuer: issuer, fetcher });
  assert.equal(result.status, 'ready');
  assert.equal(result.resource_metadata_path, pathMetadata);
  assert.equal(result.resource_binding, 'exact');
  assert.equal(result.declared_resource, resource);
  assert.equal(result.checks.discovery.documents[1].resource_binding, 'same_origin_parent');
  assert.equal(result.checks.discovery.documents[1].used_for_readiness, false);
});

test('a real Cloudflare challenge triggers exactly one extra same-origin anonymous metadata request', async () => {
  const { fetcher, calls } = fixture({ '/mcp': () => challenge(cloudflarePath),
    [rootPath]: () => json(metadata({ resource: 'https://studio.example.com' })) });
  const result = await probeStudioConnection({ resourceUrl: resource, expectedIssuer: issuer, fetcher });
  assert.equal(result.status, 'ready');
  assert.equal(result.chatgpt_connection, 'unverified');
  assert.equal(result.resource_metadata_path, cloudflarePath);
  assert.equal(result.checks.auth_challenge.resource_metadata_path, cloudflarePath);
  assert.equal(result.resource_binding, 'exact');
  assert.equal(result.declared_resource, resource);
  assert.equal(calls.length, 4);
  const extra = calls[3];
  assert.equal(extra.url, 'https://studio.example.com' + cloudflarePath);
  assert.equal(extra.init.method, 'GET');
  assert.equal(extra.init.redirect, 'manual');
  assert.equal(extra.init.credentials, 'omit');
  assert.equal(new Headers(extra.init.headers).has('Authorization'), false);
  assert.equal(new Headers(extra.init.headers).has('Cookie'), false);
  assert.equal(result.checks.discovery.documents.filter(doc => doc.used_for_readiness).length, 1);
  assert.equal(result.checks.discovery.documents[2].used_for_readiness, true);
});

test('Cloudflare origin resource binding stays unknown instead of silently treating it as /mcp', async () => {
  for (const declared of ['https://studio.example.com', 'https://studio.example.com/']) {
    const { fetcher } = fixture({ '/mcp': () => challenge(cloudflarePath),
      [cloudflarePath]: () => json(metadata({ resource: declared })) });
    const result = await probeStudioConnection({ resourceUrl: resource, expectedIssuer: issuer, fetcher });
    assert.equal(result.status, 'unknown');
    assert.equal(result.reason, 'provider_parent_resource_client_compatibility_unverified');
    assert.equal(result.resource_binding, 'same_origin_parent');
    assert.equal(result.declared_resource, declared);
    assert.equal(result.checks.issuer.expected_issuer_match, true);
    assert.equal(result.chatgpt_connection, 'unverified');
  }
});

test('wrong selected Cloudflare resources and issuers stay blocked despite correct fallback documents', async () => {
  for (const declared of ['https://different.example.com/mcp', 'https://studio.example.com/private-secret',
    resource + '?token=private-secret', 'https://user:private-secret@studio.example.com/mcp']) {
    const { fetcher } = fixture({ '/mcp': () => challenge(cloudflarePath),
      [cloudflarePath]: () => json(metadata({ resource: declared })) });
    const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
    assert.equal(result.status, 'blocked');
    assert.equal(result.resource_binding, 'mismatch');
    assert.equal(result.reason, 'resource_mismatch');
    assert.equal(Object.hasOwn(result, 'declared_resource'), false);
    assert.equal(JSON.stringify(result).includes('private-secret'), false);
    assert.equal(JSON.stringify(result).includes('different.example.com'), false);
  }
  const { fetcher } = fixture({ '/mcp': () => challenge(cloudflarePath),
    [cloudflarePath]: () => json(metadata({ authorization_servers: ['https://different.example.com'] })) });
  const result = await probeStudioConnection({ resourceUrl: resource, expectedIssuer: issuer, fetcher });
  assert.equal(result.status, 'blocked');
  assert.equal(result.reason, 'issuer_mismatch');
  assert.equal(result.checks.issuer.expected_issuer_match, false);
});

test('Cloudflare metadata fetch does not follow redirects and cannot be rescued by unused metadata', async () => {
  const { fetcher, calls } = fixture({ '/mcp': () => challenge(cloudflarePath),
    [cloudflarePath]: () => new Response('private-secret', { status: 302, headers: { Location: 'https://other.example.com/?token=private-secret' } }) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.status, 'blocked');
  assert.equal(result.reason, 'browser_redirect_not_followed');
  assert.equal(calls.length, 4);
  assert.equal(JSON.stringify(result).includes('private-secret'), false);
  assert.equal(JSON.stringify(result).includes('other.example.com'), false);
});

test('external or query-bearing Cloudflare challenge URLs are not fetched', async () => {
  for (const target of ['https://other.example.com' + cloudflarePath, 'https://studio.example.com' + cloudflarePath + '?token=private-secret']) {
    const { fetcher, calls } = fixture({ '/mcp': () => json({}, 401, { 'WWW-Authenticate': `Bearer resource_metadata="${target}"` }) });
    const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
    assert.equal(result.status, 'unknown');
    assert.equal(result.checks.auth_challenge.reason, 'challenge_metadata_outside_probe_scope');
    assert.equal(calls.length, 3);
    assert.equal(JSON.stringify(result).includes('private-secret'), false);
    assert.equal(JSON.stringify(result).includes('other.example.com'), false);
  }
});

test('malformed or insecure issuer URLs cannot be accepted as discovery evidence', async () => {
  for (const value of ['http://auth.example.com', 'https://user:password@auth.example.com', 'https://127.0.0.1', 'https://auth.example.com?token=x']) {
    const { fetcher } = fixture({ [pathMetadata]: () => json(metadata({ authorization_servers: [value] })) });
    const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
    assert.equal(result.status, 'blocked');
    assert.equal(result.checks.discovery.documents[0].reason, 'invalid_authorization_servers');
    assert.equal(JSON.stringify(result).includes('password'), false);
  }
});

test('external or unknown challenge metadata locations are not followed or falsely declared broken', async () => {
  const { fetcher, calls } = fixture({ '/mcp': () => json({}, 401, {
    'WWW-Authenticate': 'Bearer resource_metadata="https://external.example.com/private?secret=never-print"',
  }) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.status, 'unknown');
  assert.equal(result.checks.auth_challenge.reason, 'challenge_metadata_outside_probe_scope');
  assert.equal(calls.length, 3);
  assert.equal(JSON.stringify(result).includes('never-print'), false);
  assert.equal(calls.some(call => new URL(call.url).hostname === 'external.example.com'), false);
});

test('duplicate challenge parameters are unverified; scope need not be a metadata subset', async () => {
  const duplicate = fixture({ '/mcp': () => json({}, 401, {
    'WWW-Authenticate': `Bearer resource_metadata="https://studio.example.com${pathMetadata}", resource_metadata="https://studio.example.com${rootPath}"`,
  }) });
  assert.equal((await probeStudioConnection({ resourceUrl: resource, fetcher: duplicate.fetcher })).status, 'unknown');
  const scoped = fixture({ [pathMetadata]: () => json(metadata({ scopes_supported: ['different:scope'] })),
    [rootPath]: () => json(metadata({ scopes_supported: ['different:scope'] })) });
  assert.equal((await probeStudioConnection({ resourceUrl: resource, fetcher: scoped.fetcher })).status, 'ready');
});

test('network failures and fetch timeouts stay unknown without exposing error text', async () => {
  const failed = await probeStudioConnection({ resourceUrl: resource, fetcher: async () => { throw new Error('secret-in-network-error'); } });
  assert.equal(failed.status, 'unknown');
  assert.equal(failed.checks.auth_challenge.reason, 'network_error');
  assert.equal(JSON.stringify(failed).includes('secret-in-network-error'), false);
  const timed = await probeStudioConnection({ resourceUrl: resource, timeoutMs: 5, fetcher: async () => new Promise(() => {}) });
  assert.equal(timed.status, 'unknown');
  assert.equal(timed.checks.auth_challenge.reason, 'timeout');
});

test('a stalled response body is cancelled on timeout and remains unknown', async () => {
  let cancelled = 0;
  const fetcher = async () => new Response(new ReadableStream({ cancel() { cancelled++; } }), { headers: { 'Content-Type': 'application/json' } });
  const result = await probeStudioConnection({ resourceUrl: resource, timeoutMs: 5, fetcher });
  assert.equal(result.status, 'unknown');
  assert.equal(cancelled, 3);
});

test('oversized response bodies and declared content lengths are bounded without logging the body', async () => {
  for (const declared of [false, true]) {
    let cancelled = false;
    const { fetcher } = fixture({ [pathMetadata]: () => new Response(new ReadableStream({
      start(controller) { controller.enqueue(new TextEncoder().encode('sensitive'.repeat(100))); },
      cancel() { cancelled = true; },
    }), { headers: { 'Content-Type': 'application/json', ...(declared ? { 'Content-Length': '9999999' } : {}) } }) });
    const result = await probeStudioConnection({ resourceUrl: resource, fetcher, maxBodyBytes: 512 });
    assert.equal(result.status, 'blocked');
    assert.equal(result.checks.discovery.documents[0].reason, 'response_too_large');
    assert.equal(cancelled, true);
    assert.equal(JSON.stringify(result).includes('sensitive'), false);
  }
});

test('anonymous initialize success does not claim OAuth, tool discovery, or ChatGPT authorization', async () => {
  const { fetcher, calls } = fixture({ '/mcp': () => json({ jsonrpc: '2.0', id: 'connection-probe', result: {
    protocolVersion: '2025-11-25', capabilities: { tools: {} }, serverInfo: { name: 'fixture', version: '1' },
  } }) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.status, 'unknown');
  assert.equal(result.checks.auth_challenge.reason, 'anonymous_initialize_oauth_unverified');
  assert.equal(result.chatgpt_connection, 'unverified');
  assert.equal(calls.length, 3);
});

test('strict URL validation prevents any request for credentials, query strings, IPs, or wrong paths', async () => {
  for (const url of ['http://studio.example.com/mcp', 'https://u:secret@studio.example.com/mcp', resource + '?token=secret', resource + '#secret',
    'https://127.0.0.1/mcp', 'https://[::1]/mcp', 'https://2130706433/mcp', 'https://host.internal/mcp', 'https://studio.example.com:8443/mcp',
    'https://studio.example.com', resource + '/', 'https://studio.example.com/other', ' https://studio.example.com/mcp']) {
    let calls = 0;
    const result = await probeStudioConnection({ resourceUrl: url, fetcher: async () => { calls++; throw new Error(); } });
    assert.equal(result.status, 'blocked');
    assert.equal(result.reason, 'invalid_probe_configuration');
    assert.equal(calls, 0);
    assert.equal(JSON.stringify(result).includes('secret'), false);
  }
});

test('CLI emits one safe JSON, reads only the explicit resource env, and rejects credential flags', async () => {
  let output = '';
  const { calls, fetcher } = fixture();
  const exit = await runCLI([], { fetcher, env: { CONTENT_MCP_RESOURCE: resource, OPENAI_API_KEY: 'secret-api', COOKIE: 'secret-cookie', ACCESS_TOKEN: 'secret-token' }, write: text => { output += text; } });
  assert.equal(exit, 0);
  assert.equal(output.trim().split('\n').length, 1);
  assert.equal(JSON.parse(output).status, 'ready');
  assert.equal(/secret-api|secret-cookie|secret-token/.test(output), false);
  assert.equal(/secret-api|secret-cookie|secret-token/.test(JSON.stringify(calls)), false);
  output = '';
  const rejected = await runCLI(['--resource', resource, '--token', 'secret-token'], { fetcher, env: {}, write: text => { output += text; } });
  assert.equal(rejected, 2);
  assert.equal(JSON.parse(output).reason, 'invalid_arguments');
  assert.equal(output.includes('secret-token'), false);
  assert.equal(calls.length, 3);
  output = '';
  assert.equal(await runCLI(['--resource', ''], { fetcher, env: { CONTENT_MCP_RESOURCE: resource }, write: text => { output += text; } }), 2);
  assert.equal(JSON.parse(output).reason, 'invalid_probe_configuration');
  assert.equal(calls.length, 3);
});

test('CLI distinguishes a reported blocker from a network unknown in exit status', async () => {
  let output = '';
  const blocked = fixture({ '/mcp': () => json({ error: 'connector_disabled' }, 503) });
  assert.equal(await runCLI(['--resource', resource], { fetcher: blocked.fetcher, env: {}, write: text => { output = text; } }), 1);
  assert.equal(JSON.parse(output).status, 'blocked');
  assert.equal(await runCLI(['--resource', resource], { fetcher: async () => { throw new Error(); }, env: {}, write: text => { output = text; } }), 2);
  assert.equal(JSON.parse(output).status, 'unknown');
});

test('401 discovery reports fixed header shape without revealing foreign URLs or tokens', async () => {
  const { fetcher } = fixture({ '/mcp': () => json({}, 401, {
    'WWW-Authenticate': 'Bearer realm="OAuth", error="invalid_token", resource_metadata="https://foreign.example/mcp?token=secret-x"',
  }) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  const data = result.checks.auth_challenge.challenge_header;
  assert.equal(result.status, 'unknown');
  assert.equal(data.present, true);
  assert.equal(data.scheme, 'bearer');
  assert.equal(data.metadata_class, 'other_or_invalid');
  assert.equal(data.keys.includes('resource_metadata'), true);
  assert.equal(JSON.stringify(result).includes('foreign.example'), false);
  assert.equal(JSON.stringify(result).includes('secret-x'), false);
});

test('missing WWW-Authenticate in a 401 is explicitly observable without exposing response bodies', async () => {
  const { fetcher } = fixture({ '/mcp': () => json({ error: 'secret-do-not-echo' }, 401) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.checks.auth_challenge.challenge_header.present, false);
  assert.equal(result.status, 'unknown');
  assert.equal(JSON.stringify(result).includes('secret-do-not-echo'), false);
});

test('challenge-selected same-origin metadata works without guessing the exact .well-known variant', async () => {
  const special = '/.well-known/cloudflare-access-protected-resource';
  const { fetcher, calls } = fixture({ '/mcp': () => challenge(special),
    [rootPath]: () => json(metadata({ resource: 'https://studio.example.com' })) });
  const result = await probeStudioConnection({ resourceUrl: resource, expectedIssuer: issuer, fetcher });
  assert.equal(result.status, 'ready');
  assert.equal(result.resource_metadata_path, special);
  assert.equal(result.checks.issuer.expected_issuer_match, true);
  assert.equal(calls.length, 4);
});
test('query-bearing same-origin metadata remains unfetched and never prints a token', async () => {
  const target = 'https://studio.example.com' + cloudflarePath + '?token=private-secret';
  const { fetcher, calls } = fixture({ '/mcp': () => json({}, 401, {
    'WWW-Authenticate': 'Bearer resource_metadata="' + target + '"'
  }) });
  const result = await probeStudioConnection({ resourceUrl: resource, fetcher });
  assert.equal(result.status, 'unknown');
  assert.equal(result.checks.auth_challenge.challenge_header.metadata_has_query, true);
  assert.equal(calls.length, 3);
  assert.equal(JSON.stringify(result).includes('private-secret'), false);
});
