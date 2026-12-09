/* Per-request official SDK transport; no shared sessions or credential headers. */
import { config } from 'zod/v4';
import { Server } from '@modelcontextprotocol/sdk/server/index.js';
import { WebStandardStreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js';
import { InitializeRequestSchema, ListToolsRequestSchema, CallToolRequestSchema, PingRequestSchema, McpError } from '@modelcontextprotocol/sdk/types.js';
import { StudioAuthError } from './studio-mcp-auth.mjs';
import { StudioToolInputError } from './studio-mcp-tools.mjs';

// Workers forbid runtime code generation. Use Zod's interpreter. Existing
// explicit business validation remains in studio-mcp-tools.mjs.
config({ jitless: true });
export const STUDIO_PROTOCOLS = Object.freeze(['2025-11-25', '2025-06-18', '2025-03-26']);
const schemaCompilerDisabled = Object.freeze({ getValidator() { throw new McpError(-32601, 'Unsupported capability'); } });
const safeMessages = Object.freeze({ '-32700': 'Parse error', '-32600': 'Invalid Request', '-32601': 'Method not found',
  '-32602': 'Invalid parameters', '-32603': 'Internal error', '-32000': 'Request rejected', '-32001': 'Request unavailable' });
function only(params, keys) {
  if (Object.keys(params || {}).some(key => !keys.includes(key))) throw new McpError(-32602, 'Invalid parameters');
}

export async function dispatchStudioRPC({ request, message, toolset }) {
  // SDK Protocol dispatch turns schema parsing exceptions into generic internal
  // errors. Validate with the same official schemas first so malformed client
  // arguments retain the deployed InvalidParams contract without raw details.
  const schemas = { initialize: InitializeRequestSchema, 'tools/list': ListToolsRequestSchema,
    'tools/call': CallToolRequestSchema, ping: PingRequestSchema };
  const schema = Object.hasOwn(schemas, message.method) ? schemas[message.method] : undefined;
  if (schema && !schema.safeParse(message).success) return Response.json({ jsonrpc: '2.0', id: message.id,
    error: { code: -32602, message: 'Invalid parameters' } });
  const server = new Server({ name: 'x-content-studio', version: '1.4.0' }, {
    capabilities: { tools: { listChanged: false } }, instructions: toolset.instructions,
    jsonSchemaValidator: schemaCompilerDisabled,
  });
  let authorityError;
  // SDK validation messages may contain private inputs. Never send them to logs
  // or diagnostics; only fixed RPC error messages leave this module.
  server.onerror = () => {};
  server.setRequestHandler(ListToolsRequestSchema, async () => {
    const params = message.params || {}; only(params, ['_meta', 'cursor']);
    if (params.cursor !== undefined && params.cursor !== '') throw new McpError(-32602, 'Invalid parameters');
    return { tools: toolset.tools };
  });
  server.setRequestHandler(CallToolRequestSchema, async () => {
    const params = message.params || {}; only(params, ['name', 'arguments', '_meta']);
    try { return await toolset.invoke(params.name, params.arguments); }
    catch (error) {
      if (error instanceof StudioAuthError) { authorityError = error; throw new McpError(-32602, 'Permission denied'); }
      if (error instanceof StudioToolInputError) throw new McpError(-32602, 'Invalid tool arguments');
      throw new McpError(-32603, 'Internal error');
    }
  });
  server.setRequestHandler(PingRequestSchema, async () => { only(message.params || {}, ['_meta']); return {}; });
  const transport = new WebStandardStreamableHTTPServerTransport({ sessionIdGenerator: undefined,
    enableJsonResponse: true, maxRequestBodySize: 131072 });
  try {
    await server.connect(transport);
    // Authenticated identity stays in the toolset closure. The SDK sees protocol
    // headers only, never bearer tokens, cookies or Cloudflare assertions.
    const headers = new Headers({ Accept: 'application/json, text/event-stream', 'Content-Type': 'application/json' });
    const version = request.headers.get('MCP-Protocol-Version'); if (version) headers.set('MCP-Protocol-Version', version);
    const protocolRequest = new Request(request.url, { method: 'POST', headers, signal: request.signal });
    // Preserve the existing three-version policy instead of introducing older
    // protocols as an accidental side effect of this SDK replacement.
    const input = message.method === 'initialize' && typeof message.params?.protocolVersion === 'string'
      && !STUDIO_PROTOCOLS.includes(message.params.protocolVersion)
      ? { ...message, params: { ...message.params, protocolVersion: STUDIO_PROTOCOLS[0] } } : message;
    const response = await transport.handleRequest(protocolRequest, { parsedBody: input });
    if (authorityError) throw authorityError;
    if (response.status === 202) return new Response(null, { status: 202 });
    const body = await response.json();
    if (body.error) {
      const code = Object.hasOwn(safeMessages, String(body.error.code)) ? body.error.code : -32603;
      return Response.json({ jsonrpc: '2.0', id: body.id ?? null, error: { code, message: safeMessages[code] } }, { status: response.status });
    }
    return Response.json(body, { status: response.status });
  } finally {
    // Fully consume JSON before cleanup; no isolate retains another request's
    // owner, active stream, cancellation map or operation handler.
    await server.close();
  }
}
