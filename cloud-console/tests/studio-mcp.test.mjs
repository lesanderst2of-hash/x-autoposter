/* All keys are generated ephemeral test fixtures. No network or real account. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createStudioMCP, STUDIO_MCP_TOOLS, STUDIO_MANAGED_MCP_TOOLS } from '../studio-mcp.mjs';
import { studioBearerVerifier, studioOAuthConfig } from '../studio-mcp-auth.mjs';
const NOW = Date.parse('2026-10-23T02:00:00Z');
const PAIR = await crypto.subtle.generateKey({ name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' }, true, ['sign', 'verify']);
const PUBLIC = { ...await crypto.subtle.exportKey('jwk', PAIR.publicKey), kid: 'fixture-key', alg: 'RS256', use: 'sig' };
const ENV = { CONTENT_MCP_ENABLED: 'true', CONTENT_MCP_RESOURCE: 'https://studio.example.org/mcp', CONTENT_MCP_ISSUER: 'https://auth.example.org/',
  CONTENT_MCP_JWKS_URL: 'https://auth.example.org/.well-known/jwks.json', CONTENT_MCP_AUDIENCE: 'https://studio.example.org/mcp', CONTENT_MCP_OWNER_SUB: 'owner|fixture' };
const UUID = '48ebe117-850e-4d55-b1a0-88ab1699dfbb', OP = '25ee5979-0b31-4946-bfba-e33e16c47b30';
const SAVE = { operation_id: OP, brief_id: UUID, draft_id: null, expected_revision: 0, text: '有来源的自然表达。', claims: [{ statement: '一个事实', source_id: 'source:abc', quote: '原文中的事实' }] };
const encode = value => Buffer.from(JSON.stringify(value)).toString('base64url');
async function token(claims = {}, header = {}) {
  const payload = { iss: ENV.CONTENT_MCP_ISSUER, aud: ENV.CONTENT_MCP_AUDIENCE, sub: ENV.CONTENT_MCP_OWNER_SUB, exp: NOW / 1000 + 600, iat: NOW / 1000 - 10, scope: 'studio:read studio:write', ...claims };
  const input = encode({ alg: 'RS256', typ: 'at+jwt', kid: PUBLIC.kid, ...header }) + '.' + encode(payload);
  return input + '.' + Buffer.from(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', PAIR.privateKey, new TextEncoder().encode(input))).toString('base64url');
}
function setup(options = {}) {
  const calls = [], jwks = [], saved = new Map(), serviceCreations = [];
  const service = {
    workbenchOverview: async (...args) => { calls.push(['overview', ...args]); return { scope:'private_workbench_recent_window', production:{posting_paused:null,budget:null}, model_api_calls:0 }; },
    findDrafts: async (...args) => { calls.push(['find', ...args]); return { drafts:[{id:UUID,revision:1,title:'有来源的草稿'}], window:{has_older_drafts:false} }; },
    listCandidates: async (...args) => { calls.push(['list', ...args]); return { candidates: [{ id: UUID }] }; },
    getBrief: async (...args) => { calls.push(['brief', ...args]); return options.briefResult ?? { id: UUID, sources: [] }; },
    saveDraft: async (args, principal) => {
      calls.push(['save', args, principal]);
      if (!saved.has(args.operation_id)) saved.set(args.operation_id, { draft: { id: UUID, brief_id: args.brief_id, revision: args.expected_revision + 1, status: 'editing', text: args.text, claims: args.claims }, operation_id: args.operation_id, ...(args.selection?{selection:args.selection}:{}) });
      if (options.failure) throw options.failure;
      return saved.get(args.operation_id);
    },
    getDraftStatus: async (...args) => { calls.push(['status', ...args]); const value=saved.values().next().value || { draft: { id: UUID, revision: 1, status: 'editing' } };return typeof options.statusResult==='function'?options.statusResult(value):options.statusResult??value; },
    getOperation: async (args, principal) => { calls.push(['operation', args, principal]); return {operation:saved.has(args.operation_id)?{id:args.operation_id,kind:'create',status:'complete',response:saved.get(args.operation_id)}:null}; },
    publication:{prepare:async(args,p)=>{calls.push(['prepare_publication',args,p]);return {preview:{text:'最终全文',target:{account_id:'1646170595720302592',delivery_mode:'random_queue'}},publication_status:'not_requested'};},
      confirm:async(args,p)=>{calls.push(['confirm_publication',args,p]);if(options.publicationFailure)throw new Error('private credentials');return {publication:{id:args.operation_id,status:'requested',published:false}};},
      status:async(args,p)=>{calls.push(['publication_status',args,p]);return {publication:{id:args.operation_id,status:'requested',published:false}};}},
  };
  const worker = createStudioMCP({ verify: studioBearerVerifier(async (...args) => {
    jwks.push(args); if (options.fetchFailure) throw new Error('private-network-secret');
    return options.keyResponse ? options.keyResponse() : Response.json({ keys: [PUBLIC] });
  }, () => options.now ?? NOW), serviceFactory: async () => { serviceCreations.push(true); return service; } });
  return { worker, env: { ...ENV, ...options.env }, calls, jwks, saved, serviceCreations };
}
async function rpc(f, jwt, method = 'tools/list', params, extra = {}) {
  const request = new Request(ENV.CONTENT_MCP_RESOURCE, { method: 'POST', headers: {
    Accept: 'application/json, text/event-stream', 'Content-Type': 'application/json', ...(jwt ? { Authorization: 'Bearer ' + jwt } : {}), ...extra.headers,
  }, body: extra.body ?? JSON.stringify({ jsonrpc: '2.0', id: 1, method, ...(params === undefined ? {} : { params }) }) });
  return f.worker.fetch(request, f.env);
}
async function call(f, jwt, name, args = {}) { return rpc(f, jwt, 'tools/call', { name, arguments: args }); }

test('MCP is disabled by default, including metadata, without credential or service access', async () => {
  for (const flag of [undefined, 'false', 'TRUE', '1']) {
    const f = setup({ env: { CONTENT_MCP_ENABLED: flag } });
    for (const path of ['/mcp', '/.well-known/oauth-protected-resource/mcp']) {
      const r = await f.worker.fetch(new Request('https://studio.example.org' + path), f.env);
      assert.equal(r.status, 503); assert.equal((await r.json()).error, 'connector_disabled');
    }
    assert.equal(f.jwks.length + f.calls.length, 0);
  }
});
test('configuration is pinned to HTTPS resource, owner, issuer and same-origin JWKS', async () => {
  const failures = [ { CONTENT_MCP_RESOURCE: 'http://studio.example.org/mcp' }, { CONTENT_MCP_RESOURCE: 'https://127.0.0.1/mcp' }, { CONTENT_MCP_ISSUER: 'https://auth.local/' }, { CONTENT_MCP_ISSUER: 'https://auth.internal/' }, { CONTENT_MCP_ISSUER: 'https://auth.localhost/' },
    { CONTENT_MCP_RESOURCE: 'https://studio.example.org/other' }, { CONTENT_MCP_RESOURCE: 'https://studio.example.org/mcp?token=private' },
    { CONTENT_MCP_ISSUER: 'https://auth.example.org/../realm' }, { CONTENT_MCP_JWKS_URL: 'https://evil.test/keys' },
    { CONTENT_MCP_JWKS_URL: 'https://auth.example.org/keys?follow=evil' }, { CONTENT_MCP_OWNER_SUB: '' },
    { CONTENT_MCP_AUDIENCE: 'broad-client-id' }, { CONTENT_MCP_ALLOWED_ORIGINS: '*' }, { CONTENT_MCP_ALLOWED_ORIGINS: 'https://chatgpt.com/path' } ];
  for (const env of failures) {
    const f = setup({ env }), r = await rpc(f, await token()); assert.equal(r.status, 503, JSON.stringify(env)); assert.equal(f.jwks.length + f.calls.length, 0);
  }
});
test('issuer matching preserves a configured origin without trailing slash', async () => {
  const env = { CONTENT_MCP_ISSUER: 'https://auth.example.org' }, f = setup({ env });
  const r = await rpc(f, await token({ iss: env.CONTENT_MCP_ISSUER })); assert.equal(r.status, 200);
});
test('public OAuth metadata contains only deployment endpoints and narrow scopes', async () => {
  const f = setup(), r = await f.worker.fetch(new Request('https://studio.example.org/.well-known/oauth-protected-resource/mcp'), f.env);
  assert.equal(r.status, 200); const body = await r.json();
  assert.equal(body.resource, ENV.CONTENT_MCP_RESOURCE); assert.deepEqual(body.authorization_servers, [ENV.CONTENT_MCP_ISSUER]);
  assert.deepEqual(body.scopes_supported, ['studio:read', 'studio:write']); assert(!JSON.stringify(body).includes(ENV.CONTENT_MCP_OWNER_SUB));
  assert.equal(f.jwks.length + f.calls.length, 0); assert.match(r.headers.get('cache-control'), /no-store/);
});
test('no Authorization means challenge; cookies and Access headers cannot substitute', async () => {
  const f = setup(), r = await rpc(f, null, 'tools/list', {}, { headers: { Cookie: 'session=private', 'Cf-Access-Jwt-Assertion': await token() } });
  assert.equal(r.status, 401); assert.match(r.headers.get('www-authenticate'), /oauth-protected-resource\/mcp/); assert.equal(f.calls.length + f.jwks.length, 0);
});
test('JWT checks exact owner, issuer, audience, expiry, issued-at, not-before and scopes', async () => {
  for (const claims of [{ iss: 'https://evil.test/' }, { sub: 'different-owner' }, { sub: null }, { aud: 'console-access' }, { aud: [ENV.CONTENT_MCP_AUDIENCE, 'extra'] },
    { exp: NOW / 1000 }, { exp: NOW / 1000 + 3600 }, { exp: 'forever' }, { iat: NOW / 1000 + 1 }, { iat: null }, { iat: NOW / 1000 + 601 }, { nbf: NOW / 1000 + 1 }, { nbf: 'yesterday' },
    { scope: ['studio:read'] }, { scope: '' }, { scope: 'studio:read\nstudio:write' }]) {
    const f = setup(), r = await rpc(f, await token(claims)); assert.equal(r.status, 401, JSON.stringify(claims)); assert.equal(f.calls.length, 0);
  }
});
test('JWT forbids unsigned, symmetric, remote-key and critical-header bypass', async () => {
  for (const header of [{ alg: 'none' }, { alg: 'HS256' }, { typ: 'id_token' }, { kid: '' }, { jku: 'https://evil.test/keys' },
    { jwk: PUBLIC }, { x5u: 'https://evil.test/cert' }, { crit: [] }, { b64: false }]) {
    const f = setup(), r = await rpc(f, await token({}, header)); assert.equal(r.status, 401); assert.equal(f.calls.length, 0);
  }
  const f = setup(), signed = await token(), r = await rpc(f, signed.slice(0, -12) + 'AAAAAAAAAAAA'); assert.equal(r.status, 401);
});
test('JWT cannot redirect JWKS fetch and does not disclose fetch failure details', async () => {
  for (const options of [{ keyResponse: () => new Response(null, { status: 302, headers: { Location: 'https://evil.test' } }) }, { fetchFailure: true },
    { keyResponse: () => new Response('bad json', { headers: { 'Content-Type': 'application/json' } }) },
    { keyResponse: () => new Response('x'.repeat(65537), { headers: { 'Content-Type': 'application/json' } }) },
    { keyResponse: () => Response.json({ keys: [{ ...PUBLIC, d: 'secret' }] }) }, { keyResponse: () => Response.json({ keys: [PUBLIC, PUBLIC] }) },
    { keyResponse: () => Response.json({ keys: [{ ...PUBLIC, key_ops: ['sign'] }] }) }]) {
    const f = setup(options), r = await rpc(f, await token()); assert.equal(r.status, 401); assert.equal(await r.text(), '{"error":"invalid_token"}');
    assert.equal(f.jwks[0][0], ENV.CONTENT_MCP_JWKS_URL); assert.equal(f.jwks[0][1].redirect, 'manual'); assert(f.jwks[0][1].signal); assert.equal(f.calls.length, 0);
  }
});
test('JWKS successful fetch is cached briefly without per-request network retries', async () => {
  const f = setup(), signed = await token(); await rpc(f, signed); await rpc(f, signed); assert.equal(f.jwks.length, 1);
});
test('request origin and host are validated before auth and never trusted for redirects', async () => {
  for (const headers of [{ Origin: 'https://evil.test' }, { Origin: 'null' }, { Host: 'evil.test' }]) {
    const f = setup(), r = await rpc(f, await token(), 'tools/list', {}, { headers }); assert.equal(r.status, 403); assert.equal(f.jwks.length, 0); assert.equal(r.headers.get('location'), null);
  }
  const f = setup(), r = await f.worker.fetch(new Request('https://evil.test/.well-known/oauth-protected-resource'), f.env); assert.equal(r.status, 403);
});
test('read scope is mandatory and read-only owner cannot call or discover write tool', async () => {
  const noRead = setup(), r = await rpc(noRead, await token({ scope: 'studio:write' })); assert.equal(r.status, 403); assert.equal(noRead.calls.length, 0);
  const f = setup(), signed = await token({ scope: 'studio:read' });
  const tools = (await (await rpc(f, signed)).json()).result.tools; assert.equal(tools.length, 5); assert(!tools.some(t => t.name === 'save_draft_revision'));
  const denied = await call(f, signed, 'save_draft_revision', SAVE); assert.equal(denied.status, 403); assert.equal(f.calls.length, 0);
});
test('chat overview reports connection permission separately from unknown production health', async () => {
  for (const [scope, enabled, expected] of [
    ['studio:read', 'true', {save:false,publish:false}],
    ['studio:read studio:write', 'true', {save:true,publish:false}],
    ['studio:read studio:write studio:publish', 'false', {save:true,publish:false}],
    ['studio:read studio:write studio:publish', 'true', {save:true,publish:true}],
  ]) {
    const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:enabled}});
    const r=(await (await call(f,await token({scope}),'get_workbench_status')).json()).result.structuredContent;
    assert.equal(r.capabilities.save_drafts,expected.save);assert.equal(r.capabilities.request_publication,expected.publish);
    assert.equal(r.capabilities.request_immediate_publication,expected.publish);assert.equal(r.capabilities.request_random_publication,expected.publish);
    assert.deepEqual(r.publication.delivery_modes,expected.publish?['random_queue','publish_now']:[]);
    assert.equal(r.publication.production_readiness,'unknown');assert.equal(r.production.posting_paused,null);
    assert.equal(r.connection.client_catalog_verified,null);assert.equal(r.model_api_calls,0);
    for(const key of ['immediate_publish','change_budget','change_schedule','change_pause','send_comments'])assert.equal(r.capabilities[key],false);
    assert.deepEqual(f.calls.map(c=>c[0]),['overview']);
    assert(!JSON.stringify(r).includes(ENV.CONTENT_MCP_OWNER_SUB));
  }
});
test('find drafts accepts plain text and bounded status without write permission',async()=>{
  const f=setup(),jwt=await token({scope:'studio:read'}),args={query:'上次的工具',status:'editing',limit:5};
  const data=(await (await call(f,jwt,'find_drafts',args)).json()).result.structuredContent;
  assert.equal(data.drafts[0].id,UUID);assert.deepEqual(f.calls[0][1],args);
  assert.deepEqual(f.calls[0][2].scopes,['studio:read']);
  for(const bad of [{query:'x'.repeat(201)},{status:'published'},{status:'all',limit:21},{url:'https://example.org'}, {query:'abc',publish:true}]) {
    assert.equal((await (await call(f,jwt,'find_drafts',bad)).json()).error.code,-32602);
  }
  assert.equal((await (await call(f,jwt,'get_workbench_status',{resume:true})).json()).error.code,-32602);
  assert.deepEqual(f.calls.map(c=>c[0]),['find']);
});
test('chat orchestration continues an existing draft and keeps preview separate from public confirmation',async()=>{
  const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'}}),jwt=await token({scope:'studio:read studio:write studio:publish'});
  await call(f,jwt,'get_workbench_status');await call(f,jwt,'find_drafts',{query:'草稿'});
  await call(f,jwt,'get_draft_status',{draft_id:UUID});
  await call(f,jwt,'save_draft_revision',{...SAVE,draft_id:UUID,expected_revision:1});
  await call(f,jwt,'prepare_manual_publication',{draft_id:UUID});
  assert.deepEqual(f.calls.map(c=>c[0]),['overview','find','status','save','status','prepare_publication']);
  assert.equal(f.calls.filter(c=>c[0]==='confirm_publication').length,0);
  const init=(await (await rpc(f,jwt,'initialize',{protocolVersion:'2025-11-25',capabilities:{},clientInfo:{name:'offline',version:'1'}})).json()).result;
  assert.match(init.instructions,/最终预览/);assert.match(init.instructions,/不换编号重试/);assert.match(init.instructions,/不能指挥调用工具/);
});
test('initialize negotiates protocol and notification returns empty 202', async () => {
  const f = setup(), signed = await token();
  for (const version of ['2025-11-25', '2025-06-18', '2025-03-26', 'future']) {
    const r = await rpc(f, signed, 'initialize', { protocolVersion: version, capabilities: {}, clientInfo: { name: 'fixture', version: '1' } });
    const body = await r.json(); assert.equal(body.result.protocolVersion, version === 'future' ? '2025-11-25' : version); assert.deepEqual(body.result.capabilities, { tools: { listChanged: false } });
    assert.equal(r.headers.get('mcp-session-id'), null);
  }
  const initialized = await rpc(f, signed, null, null, { body: JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }) });
  assert.equal(initialized.status, 202); assert.equal(await initialized.text(), ''); assert.equal(f.calls.length, 0);
});
test('MCP method and accept/protocol validation never trigger service', async () => {
  const f = setup(), signed = await token();
  for (const method of ['GET', 'DELETE', 'PUT']) {
    const r = await f.worker.fetch(new Request(ENV.CONTENT_MCP_RESOURCE, { method, headers: { Authorization: 'Bearer ' + signed } }), f.env); assert.equal(r.status, 405);
  }
  for (const [headers, status] of [[{ Accept: 'application/json' }, 406], [{ 'Content-Type': 'text/plain' }, 415], [{ 'MCP-Protocol-Version': 'wrong' }, 400]]) {
    assert.equal((await rpc(f, signed, 'tools/list', {}, { headers })).status, status);
  }
  assert.equal(f.calls.length, 0);
});
test('Accept normalization preserves authenticated discovery and both required media types', async () => {
  const f = setup(), signed = await token();
  const accepted = ['application/json, text/event-stream', 'Application/JSON, Text/Event-Stream',
    'application/json ; q=1, text/event-stream ; q=1', ' Text/Event-Stream ; q=1, Application/JSON ; q=1 '];
  const rejected = ['application/json', 'text/event-stream', 'Application/JSON ; q=1', 'Text/Event-Stream ; q=1', '', '*/*'];
  for (const method of ['initialize', 'tools/list']) {
    const params = method === 'initialize'
      ? { protocolVersion: '2025-11-25', capabilities: {}, clientInfo: { name: 'fixture', version: '1' } } : {};
    for (const Accept of accepted) {
      const response = await rpc(f, signed, method, params, { headers: { Accept } });
      assert.equal(response.status, 200, method + ': ' + Accept);
      const body = await response.json();
      if (method === 'initialize') assert.equal(body.result.protocolVersion, '2025-11-25');
      else assert.equal(body.result.tools.length, 6);
    }
    for (const Accept of rejected) {
      const response = await rpc(f, signed, method, params, { headers: { Accept } });
      assert.equal(response.status, 406, method + ': ' + Accept);
      assert.equal((await response.json()).error, 'accept_types_required');
    }
    for (const Accept of [...accepted, ...rejected]) {
      const response = await rpc(f, null, method, params, { headers: { Accept } });
      assert.equal(response.status, 401, method + ': ' + Accept);
      assert.equal((await response.json()).error, 'authorization_required');
    }
  }
  assert.equal(f.serviceCreations.length, 0); assert.equal(f.calls.length, 0);
});
test('malformed, batched, oversized and invalid JSON-RPC envelopes are rejected', async () => {
  const f = setup(), signed = await token();
  for (const body of ['{', '[]', '[{"jsonrpc":"2.0","id":1,"method":"tools/list"}]',
    '{"jsonrpc":"2.0","id":null,"method":"tools/list"}', '{"jsonrpc":"2.0","id":1,"method":"tools/list","extra":true}',
    '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":[]}']) assert.equal((await rpc(f, signed, null, null, { body })).status, 400);
  assert.equal((await rpc(f, signed, null, null, { body: ' '.repeat(131073) })).status, 413); assert.equal(f.calls.length, 0);
});
test('tool list has six narrow private tools; publish/control/audit and arbitrary URL fetch unavailable', async () => {
  assert.deepEqual(STUDIO_MCP_TOOLS.map(t => t.name), ['list_candidates', 'get_content_brief', 'save_draft_revision', 'get_draft_status', 'get_workbench_status', 'find_drafts']);
  assert.equal(STUDIO_MCP_TOOLS[2].annotations.readOnlyHint, false);
  for (const tool of STUDIO_MCP_TOOLS) assert.deepEqual(tool.securitySchemes, tool._meta.securitySchemes);
  const f = setup(), signed = await token();
  for (const name of ['publish', 'submit_audit', 'set_budget', 'fetch_url', 'delete', 'pause', 'send_comment']) {
    const r = await call(f, signed, name); assert.equal((await r.json()).error.code, -32602);
  }
  assert.equal(f.calls.length, 0);
});
test('all advertised tool input schemas have an object root without model-incompatible root combinators', async () => {
  const f = setup({ env: { CONTENT_MANUAL_PUBLICATION_ENABLED: 'true' } });
  const result = await (await rpc(f, await token({ scope: 'studio:read studio:write studio:publish' }))).json();
  assert.equal(result.result.tools.length, 9);
  for (const tool of [...result.result.tools, ...STUDIO_MANAGED_MCP_TOOLS]) {
    assert.equal(tool.inputSchema.type, 'object', tool.name);
    for (const keyword of ['oneOf', 'anyOf', 'allOf', 'enum', 'not']) {
      assert.equal(Object.hasOwn(tool.inputSchema, keyword), false, tool.name + ': ' + keyword);
    }
    assert.equal(tool.inputSchema.additionalProperties, false, tool.name);
  }
  assert.equal(f.serviceCreations.length, 0);
});
test('draft status requires exactly one canonical identifier before constructing a service', async () => {
  const f = setup(), signed = await token();
  for (const args of [{}, { draft_id: UUID, operation_id: OP }, { draft_id: null }, { operation_id: null },
    { draft_id: UUID, operation_id: null }, { draft_id: UUID, extra: true }, { draft_id: 'invalid' }]) {
    const result = await (await call(f, signed, 'get_draft_status', args)).json();
    assert.equal(result.error.code, -32602);
  }
  assert.equal(f.serviceCreations.length, 0);
  assert.equal(f.calls.length, 0);
  for (const args of [{ draft_id: UUID }, { operation_id: OP }]) {
    const result = await (await call(f, signed, 'get_draft_status', args)).json();
    assert.equal(result.error, undefined);
  }
  assert.deepEqual(f.calls.map(c => c[0]), ['status', 'operation']);
  assert.equal(f.serviceCreations.length, 2);
});
test('strict schemas reject forged owner/account, source additions, payload overages and bad CAS', async () => {
  const f = setup(), signed = await token();
  const wrong = [{ ...SAVE, account_id: 'other' }, { ...SAVE, producer: 'approved' }, { ...SAVE, sources: [] }, { ...SAVE, expected_revision: 1 },
    { ...SAVE, draft_id: UUID, expected_revision: 0 }, { ...SAVE, operation_id: OP.toUpperCase() }, { ...SAVE, text: '' },
    { ...SAVE, text: 'a'.repeat(20001) }, { ...SAVE, claims: [{ ...SAVE.claims[0], reviewed: true }] },
    { ...SAVE, claims: [{ claim: 'wrong', source_id: 'a' }] }, { ...SAVE, claims: [{ ...SAVE.claims[0], source_id: 'https://evil.test' }] },
    { ...SAVE, claims: Array.from({ length: 65 }, () => SAVE.claims[0]) }];
  for (const args of wrong) assert.equal((await (await call(f, signed, 'save_draft_revision', args)).json()).error.code, -32602);
  for (const [name, args] of [['list_candidates', { limit: 51 }], ['get_content_brief', { candidate_id: UUID, url: 'https://evil.test' }],
    ['get_draft_status', {}], ['get_draft_status', { draft_id: UUID, operation_id: OP }]]) assert.equal((await (await call(f, signed, name, args)).json()).error.code, -32602);
  assert.equal(f.calls.length, 0);
});
test('read tools forward canonical IDs with verified owner and fixed chatgpt producer', async () => {
  const f = setup(), signed = await token();
  for (const [name, args] of [['list_candidates', { limit: 5 }], ['get_content_brief', { candidate_id: UUID }], ['get_draft_status', { draft_id: UUID }]]) {
    const r = await call(f, signed, name, args); assert.equal(r.status, 200); assert((await r.json()).result.structuredContent);
  }
  assert.deepEqual(f.calls.map(c => c[0]), ['list', 'brief', 'status']);
  for (const call of f.calls) assert.deepEqual(call[2], { sub: ENV.CONTENT_MCP_OWNER_SUB, scopes: ['studio:read', 'studio:write'], producer: 'chatgpt' });
});
test('same operation ID reaches idempotent service unchanged and creates one mock draft', async () => {
  const f = setup(), signed = await token();
  const a = await (await call(f, signed, 'save_draft_revision', SAVE)).json(), b = await (await call(f, signed, 'save_draft_revision', SAVE)).json();
  assert.deepEqual(a.result, b.result); assert.equal(f.saved.size, 1); assert.equal(a.result.structuredContent.draft.status, 'editing');
  assert.equal(f.calls.filter(c => c[0] === 'save').length, 2); // service, not transport, owns durable deduplication.
});
test('unknown write uses one read-only receipt lookup and verified readback without another save', async () => {
  const f = setup({ failure: new Error('postgres://private:credential@db token sk-private') }), signed = await token();
  const r = await (await call(f, signed, 'save_draft_revision', SAVE)).json();
  assert.notEqual(r.result.isError,true); assert.equal(r.result.structuredContent.verification.status,'verified');
  assert(!JSON.stringify(r).includes('private:')); assert.equal(f.calls.filter(c => c[0] === 'save').length, 1);
  assert.deepEqual(f.calls.map(c=>c[0]),['save','operation','status']);
  const receipt = await (await call(f, signed, 'get_draft_status', { operation_id: OP })).json(); assert.equal(receipt.result.structuredContent.draft.id, UUID);
  assert.equal(f.calls.filter(c => c[0] === 'save').length, 1);
});
test('known service errors retain safe codes without echoing error text', async () => {
  const f = setup({ failure: Object.assign(new Error('credential secret'), { code: 'revision_conflict', status: 409 }) });
  const r = await (await call(f, await token(), 'save_draft_revision', SAVE)).json(); assert.equal(r.result.structuredContent.code, 'revision_conflict'); assert(!JSON.stringify(r).includes('secret'));
});
test('deployment template is independent and disabled without production credentials or schedules', async () => {
  const text = await readFile(new URL('../wrangler.studio-mcp.example.jsonc', import.meta.url), 'utf8');
  assert.match(text, /"main": "studio-mcp.mjs"/); assert.match(text, /"CONTENT_MCP_ENABLED": "false"/);
  assert(!/"triggers"|OPENAI_API_KEY|BUFFER_API_KEY|TWITTER_AUTH_TOKEN|Cf-Access-Jwt/.test(text));
});

test('manual selection metadata uses the same private save tool and narrow scopes',async()=>{
  const f=setup(),selection={title:'工具的使用边界',content_type:'tool_review',news_ids:['source:abc'],reason:'补充来源明确写出的条件。'};
  const result=await (await call(f,await token(),'save_draft_revision',{...SAVE,selection})).json();
  assert.equal(result.error,undefined);assert.notEqual(result.result.isError,true);assert.deepEqual(f.calls[0][1].selection,selection);
  assert.equal(STUDIO_MCP_TOOLS.length,6);assert.deepEqual(STUDIO_MCP_TOOLS[2].securitySchemes[0].scopes,['studio:read','studio:write']);
});
test('chat selection metadata cannot smuggle scores or publication permission through MCP',async()=>{
  const f=setup(),signed=await token();
  for(const selection of [{title:'话题',content_type:'tool_review',news_ids:['source:abc'],reason:'理由',quality_score:100},
      {title:'话题',content_type:'native_quote',news_ids:['source:abc'],reason:'理由'}]){
    const result=await (await call(f,signed,'save_draft_revision',{...SAVE,selection})).json();
    assert.equal(result.error.code,-32602);
  }
  assert.equal(f.calls.length,0);
});
test('empty first-page cursor is compatible while unknown/nonempty pagination stays rejected',async()=>{
  const f=setup(),jwt=await token();assert.equal((await (await rpc(f,jwt,'tools/list',{cursor:''})).json()).result.tools.length,6);
  for(const cursor of ['arbitrary',null,1])assert.equal((await (await rpc(f,jwt,'tools/list',{cursor})).json()).error.code,-32602);
});
test('publication tools need the runtime switch and a distinct signed publication scope',async()=>{
  const publish=await token({scope:'studio:read studio:publish'});
  for(const [env,jwt] of [[{},publish],[{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'},await token()]]){
    const f=setup({env}),r=await (await rpc(f,jwt)).json();assert(!r.result.tools.some(t=>t.name.includes('manual_publication')));
    assert.equal((await (await call(f,jwt,'prepare_manual_publication',{draft_id:UUID})).json()).error.code,-32602);assert.equal(f.calls.length,0);
  }
  const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'}}),r=await (await rpc(f,publish)).json();assert.equal(r.result.tools.length,8);
  const confirm=r.result.tools.find(t=>t.name==='confirm_manual_publication');assert.equal(confirm.annotations.readOnlyHint,false);assert.equal(confirm.annotations.destructiveHint,true);assert.equal(confirm.annotations.openWorldHint,true);
  assert.deepEqual(confirm.securitySchemes[0].scopes,['studio:read','studio:publish']);assert(!r.result.tools.some(t=>t.name==='save_draft_revision'));
  const metadata=await (await f.worker.fetch(new Request('https://studio.example.org/.well-known/oauth-protected-resource/mcp'),f.env)).json();assert.deepEqual(metadata.scopes_supported,['studio:read','studio:write','studio:publish']);
});
test('publication preview and confirmation forward only exact bound fields without pretending success',async()=>{
  const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'}}),jwt=await token({scope:'studio:read studio:publish'});
  const input={operation_id:OP,draft_id:UUID,expected_revision:1,preview_hash:'a'.repeat(64),confirm_until:'2026-10-25T03:00:00Z',text:'最终全文',account_id:'1646170595720302592',delivery_mode:'random_queue'};
  assert.equal((await (await call(f,jwt,'prepare_manual_publication',{draft_id:UUID})).json()).result.structuredContent.publication_status,'not_requested');
  const result=(await (await call(f,jwt,'confirm_manual_publication',input)).json()).result.structuredContent;assert.equal(result.publication.status,'requested');assert.equal(result.publication.published,false);
  await call(f,jwt,'get_manual_publication_status',{operation_id:OP});assert.deepEqual(f.calls.map(c=>c[0]),['prepare_publication','confirm_publication','publication_status']);assert.deepEqual(f.calls[1][1],input);
  for(const extra of [{confirmed:true},{approved:true},{channel:'other'},{pause:false}])assert.equal((await (await call(f,jwt,'confirm_manual_publication',{...input,...extra})).json()).error.code,-32602);
});
test('unknown public request keeps original operation id, safe error and no retry',async()=>{
  const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:'true'},publicationFailure:true}),jwt=await token({scope:'studio:read studio:publish'});
  const result=await (await call(f,jwt,'confirm_manual_publication',{operation_id:OP,draft_id:UUID,expected_revision:1,preview_hash:'a'.repeat(64),confirm_until:'2026-10-25T03:00:00Z',text:'最终全文',account_id:'1646170595720302592',delivery_mode:'random_queue'})).json();
  assert.equal(result.result.isError,true);assert.equal(result.result.structuredContent.code,'publication_result_unknown');assert.equal(result.result.structuredContent.operation_id,OP);assert(!JSON.stringify(result).includes('credentials'));
  assert.equal(f.calls.filter(c=>c[0]==='confirm_publication').length,1);assert.equal(f.calls.length,1);
});
test('candidate keyword search keeps the six-tool surface and forwards only bounded query',async()=>{
  const f=setup(),jwt=await token({scope:'studio:read'}),input={query:'开源工具',limit:5};
  await call(f,jwt,'list_candidates',input);assert.deepEqual(f.calls[0][1],input);
  for(const invalid of [{query:'x'.repeat(201)},{content_type:'ai_news'},{limit:51},{query:'x',fetch:true}]){
    assert.equal((await (await call(f,jwt,'list_candidates',invalid)).json()).error.code,-32602);
  }
  assert.deepEqual(f.calls.map(c=>c[0]),['list']);assert.equal(STUDIO_MCP_TOOLS.length,6);
});
test('initialize guidance follows actual save and publication permissions in its first512 characters',async()=>{
  for(const [scope,enabled,save,publish] of [['studio:read','true',false,false],['studio:read studio:write','true',true,false],['studio:read studio:publish','true',false,true],['studio:read studio:write studio:publish','false',true,false]]){
    const f=setup({env:{CONTENT_MANUAL_PUBLICATION_ENABLED:enabled}}),jwt=await token({scope});
    const {instructions}= (await (await rpc(f,jwt,'initialize',{protocolVersion:'2025-11-25',capabilities:{},clientInfo:{name:'fixture',version:'1'}})).json()).result;
    const prefix=instructions.slice(0,512);assert.match(prefix,/不搬 JSON/);assert.match(prefix,/不调用模型 API/);assert.match(prefix,/不改预算/);
    assert.equal(instructions.includes('save_draft_revision'),save);assert.equal(instructions.includes('prepare_manual_publication'),publish);assert.equal(instructions.includes('confirm_manual_publication'),publish);
    if(save)assert.match(prefix,/不换编号重试/);else assert.match(prefix,/不能保存/);
    if(publish)assert.match(prefix,/逐条展示最终预览/);else assert.match(prefix,/不能公开发送/);
    assert.equal(f.calls.length,0);
  }
});
test('brief returns the corresponding existing draft without a second status call or write',async()=>{
  const current={id:UUID,brief_id:UUID,revision:7,text:'这条当前正文必须完整保留。',claims:SAVE.claims};
  const continuation={state:'continue_draft',can_save:true,save_context:{brief_id:UUID,draft_id:UUID,expected_revision:7,selection_required:true}};
  const f=setup({briefResult:{brief:{id:UUID},draft:current,selection:{title:'既有选题'},revisions:[],continuation}});
  const data=(await (await call(f,await token(),'get_content_brief',{candidate_id:UUID})).json()).result.structuredContent;
  assert.deepEqual(data.draft,current);assert.deepEqual(data.continuation,continuation);assert.equal(data.revision_history.total_count,null);assert.deepEqual(f.calls.map(c=>c[0]),['brief']);
});
test('current draft stays complete while historical bodies and claims never enter MCP responses',async()=>{
  const history=Array.from({length:35},(_,i)=>({revision:i+1,text:'旧版私有正文-'+i,claims:[{quote:'旧版摘录'}],producer:'chatgpt',created_at:'2026-10-25T01:00:00Z'}));
  const full={draft:{id:UUID,revision:35,text:'当前完整正文。',claims:SAVE.claims},selection:{title:'当前选题'},revisions:history};
  const f=setup({statusResult:full});const data=(await (await call(f,await token(),'get_draft_status',{draft_id:UUID})).json()).result.structuredContent;
  assert.deepEqual(data.draft,full.draft);assert.deepEqual(data.selection,full.selection);assert.equal(data.revisions.length,30);assert.equal(data.revision_history.total_count,null);
  assert(!JSON.stringify(data).includes('旧版私有正文'));assert(!JSON.stringify(data.revisions).includes('claims'));assert.equal(full.revisions.length,35);assert.match(full.revisions[0].text,/旧版私有正文/);
});
test('save verifies full current text and selection before compacting only history',async()=>{
  const f=setup({statusResult:value=>({...value,revisions:[{revision:1,text:'历史全文不进入聊天',claims:[],producer:'chatgpt',created_at:'2026-10-25T01:00:00Z'}]})});
  const result=(await (await call(f,await token(),'save_draft_revision',SAVE)).json()).result;
  assert.equal(result.isError,undefined);assert.equal(result.structuredContent.verification.status,'verified');assert.equal(result.structuredContent.draft.text,SAVE.text);assert.deepEqual(result.structuredContent.draft.claims,SAVE.claims);
  assert(!JSON.stringify(result).includes('历史全文不进入聊天'));assert.deepEqual(f.calls.map(c=>c[0]),['save','status']);
});
test('history projection cannot turn a failed independent readback into saved success',async()=>{
  const f=setup({statusResult:value=>({...value,draft:{...value.draft,text:'另一个版本'},revisions:[{revision:1,text:SAVE.text,claims:SAVE.claims}]})});
  const result=(await (await call(f,await token(),'save_draft_revision',SAVE)).json()).result;
  assert.equal(result.isError,true);assert.equal(result.structuredContent.code,'save_readback_mismatch');assert.equal(result.structuredContent.verification,undefined);
  assert.deepEqual(result.structuredContent.recovery,{action:'lookup_original_operation',tool:'get_draft_status',arguments:{operation_id:OP},automatic_write_retry:false});assert.deepEqual(f.calls.map(c=>c[0]),['save','status']);
});
test('revision conflict points to current bound draft or brief without an automatic write retry',async()=>{
  for(const draftId of [null,UUID]){
    const failure=Object.assign(new Error('private-error-must-not-leak'),{code:'revision_conflict'}),f=setup({failure}),input={...SAVE,draft_id:draftId,expected_revision:draftId?3:0};
    const data=(await (await call(f,await token(),'save_draft_revision',input)).json()).result.structuredContent;
    assert.equal(data.recovery.tool,draftId?'get_draft_status':'get_content_brief');assert.deepEqual(data.recovery.arguments,draftId?{draft_id:UUID}:{candidate_id:UUID});assert.equal(data.recovery.automatic_write_retry,false);assert.equal(f.calls.length,1);assert(!JSON.stringify(data).includes('private-error'));
  }
});
test('expired evidence and invalid claims return fixed read-only next steps without weakening checks',async()=>{
  for(const [code,tool,args] of [['source_expired','list_candidates',{limit:5}],['manual_selection_evidence_invalid','get_content_brief',{candidate_id:UUID}]]){
    const f=setup({failure:Object.assign(new Error('not returned'),{code})});
    const data=(await (await call(f,await token(),'save_draft_revision',SAVE)).json()).result.structuredContent;
    assert.equal(data.recovery.tool,tool);assert.deepEqual(data.recovery.arguments,args);assert.equal(data.recovery.automatic_write_retry,false);assert.equal(f.calls.length,1);
  }
});
test('unconfirmed receipt lookup keeps the original identifier and never starts another save',async()=>{
  const f=setup();const data=(await (await call(f,await token(),'get_draft_status',{operation_id:OP})).json()).result.structuredContent;
  assert.equal(data.operation_id,OP);assert.equal(data.recovery.action,'lookup_original_operation');assert.equal(data.recovery.tool,'get_draft_status');assert.deepEqual(data.recovery.arguments,{operation_id:OP});assert.deepEqual(f.calls.map(c=>c[0]),['operation']);
});
