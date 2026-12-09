/* Real official SDK client/HTTP transport; ephemeral identities and in-memory services only. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import { WebStandardStreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js';
import { createStudioMCP } from '../studio-mcp.mjs';
import { studioBearerVerifier } from '../studio-mcp-auth.mjs';
import { studioManagedVerifier } from '../studio-mcp-managed-auth.mjs';

const NOW = Date.parse('2026-10-26T00:00:00Z');
const PAIR = await crypto.subtle.generateKey({ name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048,
  publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' }, true, ['sign', 'verify']);
const PUBLIC = { ...await crypto.subtle.exportKey('jwk', PAIR.publicKey), kid: 'sdk-offline-fixture', alg: 'RS256', use: 'sig' };
const ENV = { CONTENT_MCP_ENABLED: 'true', CONTENT_MCP_RESOURCE: 'https://studio.example.org/mcp',
  CONTENT_MCP_ISSUER: 'https://auth.example.org/', CONTENT_MCP_JWKS_URL: 'https://auth.example.org/jwks',
  CONTENT_MCP_AUDIENCE: 'https://studio.example.org/mcp', CONTENT_MCP_OWNER_SUB: 'sdk-owner-alpha' };
const MANAGED = { ...ENV, CONTENT_MCP_AUTH_MODE: 'cloudflare_managed_owner_app', CONTENT_MCP_OWNER_APP_POLICY_APPROVED: 'true',
  CONSOLE_ORIGIN: 'https://console.example.org', CONTENT_MCP_ACCESS_ISSUER: 'https://owner-team.cloudflareaccess.com',
  CONTENT_MCP_MANAGED_OAUTH_ISSUER: 'https://owner-team.cloudflareaccess.com',
  CONTENT_MCP_ACCESS_AUD: 'a'.repeat(64), CONTENT_MCP_ORIGINAL_CONSOLE_AUD: 'b'.repeat(64),
  CONTENT_MCP_OWNER_EMAIL: 'sdk-owner@example.org' };
const BRIEF_ID = '48ebe117-850e-4d55-b1a0-88ab1699dfbb';
const DRAFT_ID = '2895de6d-42d5-46d6-b7fb-df6fe3c3fe84';
const OTHER_DRAFT_ID = 'f79528e6-5f77-4c7a-9ecd-bad5fd46e784';
const OP_ID = '25ee5979-0b31-4946-bfba-e33e16c47b30';
const TOOL_NAMES = ['list_candidates', 'get_content_brief', 'save_draft_revision', 'get_draft_status', 'get_workbench_status', 'find_drafts'];
const SELECTION = { title: '工具的依赖边界', content_type: 'tool_review', news_ids: ['source:fixture'], reason: '解释官方说明中的适用条件。' };
const CLAIMS = [{ statement: '工具支持本地查看依赖关系。', source_id: 'source:fixture', quote: '这个工具支持在本地查看依赖关系' }];
const SAVE = { operation_id: OP_ID, brief_id: BRIEF_ID, draft_id: null, expected_revision: 0,
  text: '装之前先看清依赖关系，再决定是否适合自己的环境。', claims: CLAIMS, selection: SELECTION };
const INIT = { protocolVersion: '2025-11-25', capabilities: {}, clientInfo: { name: 'offline-sdk-fixture', version: '1' } };
const copy = value => structuredClone(value);
const encode = value => Buffer.from(JSON.stringify(value)).toString('base64url');
async function token(env = ENV, scopes = 'studio:read studio:write') {
  const claims = env.CONTENT_MCP_AUTH_MODE === 'cloudflare_managed_owner_app'
    ? { iss: env.CONTENT_MCP_ACCESS_ISSUER, aud: [env.CONTENT_MCP_ACCESS_AUD], sub: env.CONTENT_MCP_OWNER_SUB,
      email: env.CONTENT_MCP_OWNER_EMAIL, type: 'app' }
    : { iss: env.CONTENT_MCP_ISSUER, aud: env.CONTENT_MCP_AUDIENCE, sub: env.CONTENT_MCP_OWNER_SUB, scope: scopes };
  const body = encode({ alg: 'RS256', typ: 'JWT', kid: PUBLIC.kid }) + '.'
    + encode({ ...claims, iat: NOW / 1000 - 10, exp: NOW / 1000 + 590 });
  return body + '.' + Buffer.from(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', PAIR.privateKey,
    new TextEncoder().encode(body))).toString('base64url');
}
function authHeaders(env, signed) {
  return signed ? env.CONTENT_MCP_AUTH_MODE === 'cloudflare_managed_owner_app'
    ? { 'Cf-Access-Jwt-Assertion': signed } : { Authorization: 'Bearer ' + signed } : {};
}
function fixture(options = {}) {
  const env = { ...ENV, ...options.env }, calls = [], creations = [], requests = [], stores = new Map();
  const source = { id: BRIEF_ID, title: '待聊天选题资料', selection_mode: 'manual_chat', content_type: 'manual_selection',
    api_rank: 'not_requested', expires_at: '2026-10-27T00:00:00Z', expired: false,
    sources: [{ id: 'source:fixture', title: '官方工具说明', text: '这个工具支持在本地查看依赖关系。',
      publisher: '官方说明', url: 'https://example.org/tool', published_at: '2026-10-25T00:00:00Z' }] };
  function storeFor(subject) {
    if (!stores.has(subject)) stores.set(subject, { draft: null, selection: null, receipts: new Map() });
    return stores.get(subject);
  }
  async function jwks(url) {
    assert.ok(url === ENV.CONTENT_MCP_JWKS_URL || url === MANAGED.CONTENT_MCP_ACCESS_ISSUER + '/cdn-cgi/access/certs',
      'Only the injected fake JWKS endpoint may be requested');
    return Response.json({ keys: [PUBLIC] });
  }
  const worker = createStudioMCP({ verify: studioBearerVerifier(jwks, () => NOW),
    verifyManaged: studioManagedVerifier(jwks, () => NOW), serviceFactory: async currentEnv => {
      const subject = currentEnv.CONTENT_MCP_OWNER_SUB, store = storeFor(subject);
      creations.push(subject);
      function record(name, args, owner) {
        assert.equal(owner.sub, subject, 'A request must retain its own verified owner');
        calls.push({ name, args: copy(args), owner: copy(owner) });
      }
      function detail() {
        return { brief: copy(source), draft: copy(store.draft), ...(store.selection ? { selection: copy(store.selection) } : {}),
          revisions: store.draft ? [{ revision: store.draft.revision, text: '历史正文不得进入 SDK 返回', claims: CLAIMS,
            producer: 'chatgpt', created_at: '2026-10-26T00:00:00Z' }] : [],
          continuation: { state: store.draft ? 'continue_draft' : 'new_draft', can_save: true,
            save_context: { brief_id: BRIEF_ID, draft_id: store.draft?.id ?? null,
              expected_revision: store.draft?.revision ?? 0, selection_required: true } } };
      }
      return {
        workbenchOverview: async (args, owner) => {
          record('overview', args, owner);
          // Yield while another owner's request can enter the same Worker instance.
          await new Promise(resolve => setImmediate(resolve));
          return { scope: 'private_workbench_recent_window', private_fixture: subject,
            production: { posting_paused: null, budget: null }, model_api_calls: 0 };
        },
        listCandidates: async (args, owner) => { record('list', args, owner); return { briefs: [{ id: BRIEF_ID, title: source.title }], model_api_calls: 0 }; },
        getBrief: async (args, owner) => { record('brief', args, owner); return detail(); },
        findDrafts: async (args, owner) => { record('find', args, owner); return { drafts: store.draft ? [copy(store.draft)] : [], total_matches: store.draft ? 1 : 0 }; },
        saveDraft: async (args, owner) => {
          record('save', args, owner);
          if (store.receipts.has(args.operation_id)) return copy(store.receipts.get(args.operation_id));
          if (args.expected_revision !== (store.draft?.revision ?? 0)) throw Object.assign(new Error('private CAS detail'), { code: 'revision_conflict' });
          store.draft = { id: subject === ENV.CONTENT_MCP_OWNER_SUB ? DRAFT_ID : OTHER_DRAFT_ID, brief_id: BRIEF_ID,
            revision: args.expected_revision + 1, text: args.text, claims: copy(args.claims), status: 'editing', producer: 'chatgpt' };
          store.selection = copy(args.selection);
          const saved = { draft: copy(store.draft), selection: copy(args.selection), operation_id: args.operation_id };
          store.receipts.set(args.operation_id, saved);
          if (options.unknownCommit) throw new Error('RAW-UNKNOWN-COMMIT-MUST-NOT-LEAK');
          return copy(saved);
        },
        getDraftStatus: async (args, owner) => {
          record('status', args, owner);
          const result = detail();
          if (options.readbackMismatch && result.draft) result.draft.text = '与已保存版本不一致的正文';
          return result;
        },
        getOperation: async (args, owner) => {
          record('operation', args, owner);
          return { operation: store.receipts.has(args.operation_id)
            ? { id: args.operation_id, kind: 'create', status: 'complete', response: copy(store.receipts.get(args.operation_id)) } : null };
        },
      };
    } });
  async function route(input, init, currentEnv = env) {
    const request = new Request(input, init);
    assert.equal(request.url, currentEnv.CONTENT_MCP_RESOURCE, 'SDK tests must never fall through to real networking');
    let rpcMethod;
    if (request.method === 'POST') { try { rpcMethod = (await request.clone().json()).method; } catch {} }
    const response = await worker.fetch(request, currentEnv);
    assert.equal(response.headers.get('mcp-session-id'), null, 'No HTTP response may create a session');
    requests.push({ method: request.method, rpcMethod, status: response.status });
    return response;
  }
  async function rpc(method, params = {}, signed, extra = {}) {
    const currentEnv = extra.env ?? env;
    const httpMethod = extra.method ?? 'POST';
    return route(currentEnv.CONTENT_MCP_RESOURCE, { method: httpMethod,
      headers: { Accept: 'application/json, text/event-stream', 'Content-Type': 'application/json',
        ...authHeaders(currentEnv, signed), ...extra.headers },
      ...(httpMethod === 'POST' ? { body: extra.body ?? JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }) } : {}) }, currentEnv);
  }
  async function connect(t, currentEnv = env, scopes = 'studio:read studio:write', signed) {
    signed = signed === undefined ? await token(currentEnv, scopes) : signed;
    const client = new Client({ name: 'real-official-sdk-offline-test', version: '1.0.0' }, { capabilities: {} });
    const transport = new StreamableHTTPClientTransport(new URL(currentEnv.CONTENT_MCP_RESOURCE), {
      requestInit: { headers: authHeaders(currentEnv, signed) }, fetch: (input, init) => route(input, init, currentEnv),
      reconnectionOptions: { maxRetries: 0, initialReconnectionDelay: 1, maxReconnectionDelay: 1, reconnectionDelayGrowFactor: 1 },
    });
    t.after(() => client.close());
    await client.connect(transport);
    return { client, transport };
  }
  return { env, worker, calls, creations, requests, stores, rpc, connect };
}
function content(result) {
  assert.equal(result.isError, undefined);
  assert.ok(result.structuredContent && typeof result.structuredContent === 'object');
  assert.deepEqual(JSON.parse(result.content.find(item => item.type === 'text').text), result.structuredContent);
  return result.structuredContent;
}

test('official SDK client initializes and discovers six private tools without constructing a service', async t => {
  const f = fixture(), { client, transport } = await f.connect(t);
  assert.equal(client.getServerVersion().name, 'x-content-studio');
  const result = await client.listTools();
  assert.deepEqual(result.tools.map(tool => tool.name), TOOL_NAMES);
  for (const tool of result.tools) {
    assert.equal(tool.inputSchema.type, 'object');
    assert.equal(tool.inputSchema.additionalProperties, false);
    assert.ok(Array.isArray(tool._meta.securitySchemes));
    for (const keyword of ['oneOf', 'anyOf', 'allOf', 'enum', 'not']) assert.equal(Object.hasOwn(tool.inputSchema, keyword), false);
  }
  // The SDK client strips unknown top-level descriptor extensions. Verify the
  // actual wire independently so ChatGPT's top-level auth metadata is retained.
  const wire = await (await f.rpc('tools/list', {}, await token())).json();
  for (const tool of wire.result.tools) assert.deepEqual(tool.securitySchemes, tool._meta.securitySchemes);
  assert.equal(transport.sessionId, undefined);
  assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
  assert.ok(f.requests.some(request => request.rpcMethod === 'initialize' && request.status === 200));
  assert.ok(f.requests.some(request => request.rpcMethod === 'notifications/initialized' && request.status === 202));
});

test('official SDK client completes status, source, private save and original-operation readback', async t => {
  const f = fixture(), { client } = await f.connect(t);
  await client.listTools();
  const overview = content(await client.callTool({ name: 'get_workbench_status', arguments: {} }));
  assert.equal(overview.capabilities.save_drafts, true); assert.equal(overview.capabilities.request_publication, false);
  const materials = content(await client.callTool({ name: 'list_candidates', arguments: { query: '依赖', limit: 3 } }));
  const brief = content(await client.callTool({ name: 'get_content_brief', arguments: { candidate_id: materials.briefs[0].id } }));
  assert.equal(brief.continuation.save_context.expected_revision, 0);
  const saved = content(await client.callTool({ name: 'save_draft_revision', arguments: copy(SAVE) }));
  assert.equal(saved.verification.status, 'verified'); assert.equal(saved.draft.text, SAVE.text);
  assert.deepEqual(saved.draft.claims, CLAIMS); assert.deepEqual(saved.selection, SELECTION);
  assert.equal(saved.operation_id, OP_ID); assert.equal(saved.revision_history.mode, 'metadata_only');
  assert.equal(saved.revisions[0].text, undefined); assert(!JSON.stringify(saved).includes('历史正文不得进入'));
  const checked = content(await client.callTool({ name: 'get_draft_status', arguments: { operation_id: OP_ID } }));
  assert.equal(checked.verification.status, 'verified'); assert.equal(checked.draft.id, DRAFT_ID);
  const resumed = content(await client.callTool({ name: 'get_content_brief', arguments: { candidate_id: BRIEF_ID } }));
  assert.equal(resumed.draft.id, DRAFT_ID); assert.equal(resumed.continuation.state, 'continue_draft');
  assert.equal(resumed.continuation.save_context.expected_revision, 1); assert.deepEqual(resumed.selection, SELECTION);
  const found = content(await client.callTool({ name: 'find_drafts', arguments: { query: SELECTION.title } }));
  assert.equal(found.drafts[0].id, DRAFT_ID);
  assert.deepEqual(f.calls.map(call => call.name), ['overview', 'list', 'brief', 'save', 'status', 'operation', 'status', 'brief', 'find']);
  assert.equal(f.creations.length, 7); assert.equal(f.stores.get(ENV.CONTENT_MCP_OWNER_SUB).receipts.size, 1);
});

test('official SDK client accepts the existing signed managed-owner policy without fabricated provider scopes', async t => {
  const f = fixture({ env: MANAGED }), { client } = await f.connect(t);
  const result = await client.listTools(); assert.deepEqual(result.tools.map(tool => tool.name), TOOL_NAMES);
  const overview = content(await client.callTool({ name: 'get_workbench_status', arguments: {} }));
  assert.equal(overview.capabilities.save_drafts, true); assert.equal(overview.capabilities.request_publication, false);
  assert.equal(f.calls[0].owner.authorizationSource, 'fixed_owner_app_policy');
  assert.equal(f.calls[0].owner.oauthScopesVerified, false);
});

test('SDK transport receives only protocol headers after the existing managed authentication boundary', async t => {
  const original = WebStandardStreamableHTTPServerTransport.prototype.handleRequest, observed = [];
  WebStandardStreamableHTTPServerTransport.prototype.handleRequest = function(request, options) {
    observed.push({ headers: [...request.headers.keys()], authInfo: options?.authInfo });
    return original.call(this, request, options);
  };
  t.after(() => { WebStandardStreamableHTTPServerTransport.prototype.handleRequest = original; });
  const f = fixture({ env: MANAGED });
  const response = await f.rpc('tools/list', {}, await token(f.env), { headers: {
    Cookie: 'offline-private-cookie', Authorization: 'Bearer offline-private-token',
    'Cf-Access-Authenticated-User-Email': 'untrusted@example.org', 'X-Private-Fixture': 'not-for-sdk',
  } });
  assert.equal(response.status, 200); assert.equal((await response.json()).result.tools.length, 6);
  assert.equal(observed.length, 1);
  assert.ok(observed[0].headers.every(name => ['accept', 'content-type', 'mcp-protocol-version'].includes(name)));
  assert.equal(observed[0].authInfo, undefined); assert.equal(f.creations.length, 0);
});

test('official SDK readonly client cannot discover or invoke private saving', async t => {
  const f = fixture(), { client } = await f.connect(t, f.env, 'studio:read');
  assert.deepEqual((await client.listTools()).tools.map(tool => tool.name), TOOL_NAMES.filter(name => name !== 'save_draft_revision'));
  const response = await f.rpc('tools/call', { name: 'save_draft_revision', arguments: SAVE }, await token(f.env, 'studio:read'));
  assert.equal(response.status, 403); assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
});

test('anonymous official SDK initialization and raw discovery stay rejected before service creation', async t => {
  const f = fixture();
  await assert.rejects(f.connect(t, f.env, 'studio:read', null));
  for (const [method, params] of [['initialize', INIT], ['tools/list', {}]]) {
    const response = await f.rpc(method, params, null);
    assert.equal(response.status, 401); assert.match(response.headers.get('www-authenticate'), /oauth-protected-resource/);
  }
  assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
});

test('SDK stateless requests preserve direct discovery and normalized Accept without anonymous access', async () => {
  const f = fixture(), signed = await token();
  const accepted = ['application/json, text/event-stream', 'Application/JSON, Text/Event-Stream',
    'application/json ; q=1, text/event-stream ; q=1'];
  for (const [method, params] of [['initialize', INIT], ['tools/list', {}]]) {
    for (const Accept of accepted) {
      const response = await f.rpc(method, params, signed, { headers: { Accept } });
      assert.equal(response.status, 200); const body = await response.json();
      if (method === 'tools/list') assert.equal(body.result.tools.length, 6);
    }
    for (const Accept of ['application/json', 'text/event-stream', '', '*/*']) {
      assert.equal((await f.rpc(method, params, signed, { headers: { Accept } })).status, 406);
      assert.equal((await f.rpc(method, params, null, { headers: { Accept } })).status, 401);
    }
  }
  assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
});

test('authenticated GET DELETE and other methods create neither HTTP sessions nor business services', async t => {
  const f = fixture(), signed = await token(), { client, transport } = await f.connect(t);
  for (const method of ['GET', 'DELETE', 'PUT']) assert.equal((await f.rpc('tools/list', {}, signed, { method })).status, 405);
  assert.equal(transport.sessionId, undefined); assert.equal((await client.listTools()).tools.length, 6);
  assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
});

test('SDK adapter retains invalid header, origin, content type and request-size guards', async () => {
  const f = fixture(), signed = await token();
  for (const [headers, status] of [[{ 'Content-Type': 'text/plain' }, 415], [{ 'MCP-Protocol-Version': 'wrong' }, 400],
    [{ Origin: 'https://other.example.org' }, 403], [{ Host: 'other.example.org' }, 403]]) {
    assert.equal((await f.rpc('tools/list', {}, signed, { headers })).status, status);
  }
  assert.equal((await f.rpc('tools/list', {}, signed, { body: ' '.repeat(131073) })).status, 413);
  for (const body of ['{', '[]', '[{"jsonrpc":"2.0","id":1,"method":"tools/list"}]']) {
    assert.equal((await f.rpc('tools/list', {}, signed, { body })).status, 400);
  }
  assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
});

test('SDK tool validation rejects invalid arguments and unavailable capabilities before service creation', async () => {
  const f = fixture(), signed = await token();
  const inputs = [['get_draft_status', {}], ['get_draft_status', { draft_id: DRAFT_ID, operation_id: OP_ID }],
    ['get_content_brief', { candidate_id: 'not-a-uuid' }], ['list_candidates', { query: 'x'.repeat(201) }],
    ['list_candidates', { limit: 51 }], ['list_candidates', false], ['list_candidates', []],
    ['save_draft_revision', { ...SAVE, expected_revision: 1 }],
    ['save_draft_revision', { ...SAVE, draft_id: DRAFT_ID, expected_revision: 0 }],
    ['save_draft_revision', { ...SAVE, publication_status: 'published' }], ['set_budget', {}], ['prepare_manual_publication', {}]];
  for (const [name, args] of inputs) {
    const response = await f.rpc('tools/call', { name, arguments: args }, signed);
    const body = await response.json(); assert.equal(body.error.code, -32602, name);
  }
  assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
});

test('SDK protocol failures do not echo untrusted method names, arguments or malformed bodies', async () => {
  const f = fixture(), signed = await token(), marker = 'RAW-PRIVATE-FIXTURE-MUST-NOT-LEAK';
  for (const [method, params, extra] of [
    [marker, {}, {}],
    ['tools/call', { name: 'list_candidates', arguments: { query: marker.repeat(10) } }, {}],
    ['tools/list', {}, { body: '{"jsonrpc":"2.0","private":"' + marker + '"' }],
  ]) {
    const response = await f.rpc(method, params, signed, extra);
    assert.ok(response.status >= 400 || (await response.clone().json()).error);
    assert(!(await response.text()).includes(marker));
  }
  assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
});

test('unknown prototype-named RPC methods cannot match schema or phase dictionaries', async () => {
  const f = fixture(), signed = await token();
  for (const method of ['__proto__', 'constructor', 'toString', 'hasOwnProperty', 'valueOf']) {
    const response = await f.rpc(method, {}, signed);
    assert.equal(response.status, 200, method);
    const body = await response.json();
    assert.deepEqual(body.error, { code: -32601, message: 'Method not found' }, method);
  }
  assert.equal(f.creations.length, 0); assert.equal(f.calls.length, 0);
});

test('SDK private save reconciles one unknown commit through the original receipt without another write', async t => {
  const f = fixture({ unknownCommit: true }), { client } = await f.connect(t);
  const result = content(await client.callTool({ name: 'save_draft_revision', arguments: SAVE }));
  assert.equal(result.verification.status, 'verified'); assert.equal(result.operation_id, OP_ID);
  assert.deepEqual(f.calls.map(call => call.name), ['save', 'operation', 'status']);
  assert.equal(f.stores.get(ENV.CONTENT_MCP_OWNER_SUB).receipts.size, 1); assert(!JSON.stringify(result).includes('RAW-UNKNOWN'));
});

test('SDK save errors retain the original operation and do not promote mismatched readback to success', async t => {
  const f = fixture({ readbackMismatch: true }), { client } = await f.connect(t);
  const result = await client.callTool({ name: 'save_draft_revision', arguments: SAVE });
  assert.equal(result.isError, true); assert.equal(result.structuredContent.code, 'save_readback_mismatch');
  assert.equal(result.structuredContent.operation_id, OP_ID); assert.equal(result.structuredContent.verification, undefined);
  assert.equal(result.structuredContent.recovery.automatic_write_retry, false);
  assert.deepEqual(f.calls.map(call => call.name), ['save', 'status']);
});

test('SDK concurrent requests retain independent verified owners and private read/save results', { timeout: 10000 }, async t => {
  const f = fixture(), other = { ...ENV, CONTENT_MCP_OWNER_SUB: 'sdk-owner-beta' };
  const [{ client: alpha }, { client: beta }] = await Promise.all([f.connect(t), f.connect(t, other)]);
  for (let round = 0; round < 3; round++) {
    const [a, b] = await Promise.all([alpha.callTool({ name: 'get_workbench_status', arguments: {} }),
      beta.callTool({ name: 'get_workbench_status', arguments: {} })]);
    assert.equal(content(a).private_fixture, ENV.CONTENT_MCP_OWNER_SUB); assert.equal(content(b).private_fixture, other.CONTENT_MCP_OWNER_SUB);
  }
  const [a, b] = await Promise.all([alpha.callTool({ name: 'save_draft_revision', arguments: SAVE }),
    beta.callTool({ name: 'save_draft_revision', arguments: { ...SAVE, text: '另一位已核实所有者的隔离夹具正文。' } })]);
  assert.equal(content(a).draft.id, DRAFT_ID); assert.equal(content(a).draft.text, SAVE.text);
  assert.equal(content(b).draft.id, OTHER_DRAFT_ID); assert.notEqual(content(b).draft.text, SAVE.text);
  assert.equal(f.stores.size, 2); assert.equal(f.stores.get(other.CONTENT_MCP_OWNER_SUB).receipts.size, 1);
  const invalidOwner = await f.rpc('tools/list', {}, await token(other));
  assert.equal(invalidOwner.status, 401);
});
