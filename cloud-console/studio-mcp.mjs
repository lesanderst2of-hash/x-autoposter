/* HTTP and owner authorization boundary. Official SDK handles MCP dispatch;
   business tools retain existing service and independently verified receipts. */
import { StudioAuthError, studioOAuthConfig, validateStudioRequestTarget, studioBearerVerifier,
  requireStudioScopes, limitedStudioBody } from './studio-mcp-auth.mjs';
import { studioManagedConfig, studioManagedVerifier, requireManagedCapability } from './studio-mcp-managed-auth.mjs';
import { createConnectionDiagnostic } from './studio-connection-diagnostic.mjs';
import { createStudioToolset } from './studio-mcp-tools.mjs';
import { dispatchStudioRPC, STUDIO_PROTOCOLS } from './studio-mcp-protocol.mjs';
export { STUDIO_MCP_TOOLS, STUDIO_MANAGED_MCP_TOOLS } from './studio-mcp-tools.mjs';

function protect(response) {
  const headers = new Headers(response.headers);
  headers.set('Cache-Control', 'no-store, private, max-age=0'); headers.set('X-Content-Type-Options', 'nosniff');
  headers.set('Referrer-Policy', 'no-referrer'); headers.set('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'");
  headers.set('Strict-Transport-Security', 'max-age=31536000');
  return new Response(response.body, { status: response.status, headers });
}
const json = (value, status = 200, headers = {}) => protect(Response.json(value, { status, headers }));
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);

export function createStudioMCP({ verify = studioBearerVerifier(), verifyManaged = studioManagedVerifier(), serviceFactory } = {}) {
  return { async fetch(request, env, ctx) {
    const pathname = new URL(request.url).pathname;
    const diagnostic = createConnectionDiagnostic(env, ctx, request.method, request.headers.get('MCP-Protocol-Version'));
    let phase = 'ingress', initializationProtocol;
    const record = (stage, status) => {
      if (pathname === '/mcp') diagnostic.record(stage, status, stage === 'initialize' ? initializationProtocol : undefined);
    };
    const send = (value, status = 200, headers = {}) => {
      record(phase, value?.result?.isError ? 'service_error' : phase === 'protocol' && status === 406 ? 'invalid_accept'
        : phase === 'protocol' && status === 415 ? 'invalid_content_type' : status === 200 ? 'ok' : status === 202 ? 'accepted' : 'http_' + status);
      return json(value, status, headers);
    };
    const rpcError = (id, code, message, status = 200) => {
      record(phase, code === -32602 ? 'invalid_parameters' : code === -32601 ? 'unknown_method' : code === -32700 ? 'invalid_body'
        : phase === 'protocol' && code === -32600 ? 'unsupported_protocol' : 'invalid_rpc');
      return json({ jsonrpc: '2.0', id, error: { code, message } }, status);
    };
    record('ingress', 'ok');
    if (env.CONTENT_MCP_ENABLED !== 'true') return send({ error: 'connector_disabled' }, 503);
    let settings, managed = false;
    try {
      const mode = env.CONTENT_MCP_AUTH_MODE || 'jwt';
      if (!['jwt', 'cloudflare_managed_owner_app'].includes(mode)) throw new StudioAuthError(503, 'connector_not_configured');
      managed = mode === 'cloudflare_managed_owner_app';
      settings = managed ? studioManagedConfig(env) : studioOAuthConfig(env);
      phase = 'target'; validateStudioRequestTarget(request, settings); record('target', 'ok');
      if (['/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp'].includes(pathname)) {
        if (request.method !== 'GET') return send({ error: 'method_not_allowed' }, 405, { Allow: 'GET' });
        return send({ resource: settings.resource, authorization_servers: [settings.issuer],
          ...(managed ? {} : { scopes_supported: ['studio:read', 'studio:write', ...(env.CONTENT_MANUAL_PUBLICATION_ENABLED === 'true' ? ['studio:publish'] : [])] }),
          bearer_methods_supported: ['header'], resource_name: 'X 内容工作台' });
      }
      if (!['/mcp', '/connection-status'].includes(pathname)) return send({ error: 'not_found' }, 404);
      phase = 'auth';
      const principal = await (managed ? verifyManaged : verify)(request, settings, status => record('auth', status));
      if (managed) requireManagedCapability(principal, 'studio:read'); else requireStudioScopes(principal, ['studio:read']);
      record('auth', 'ok');
      if (pathname === '/connection-status') {
        if (request.method !== 'GET') return send({ error: 'method_not_allowed' }, 405, { Allow: 'GET' });
        return send(await diagnostic.read());
      }
      phase = 'protocol';
      // Stateless JSON only: no resumable stream, background task or session mutation.
      if (request.method !== 'POST') return send({ error: 'method_not_allowed' }, 405, { Allow: 'POST' });
      const version = request.headers.get('MCP-Protocol-Version');
      if (version && !STUDIO_PROTOCOLS.includes(version)) return rpcError(null, -32600, 'Unsupported protocol version', 400);
      const accept = (request.headers.get('Accept') || '').split(',').map(v => v.split(';')[0].trim().toLowerCase());
      if (!accept.includes('application/json') || !accept.includes('text/event-stream')) return send({ error: 'accept_types_required' }, 406);
      if (request.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/json') return send({ error: 'json_required' }, 415);
      phase = 'body';
      let message;
      try { message = JSON.parse(await limitedStudioBody(request.body)); }
      catch (error) { if (error instanceof StudioAuthError) throw error; return rpcError(null, -32700, 'Parse error', 400); }
      // Preserve the bounded single-operation envelope policy. The SDK validates
      // MCP schemas and handles initialization, notifications and request dispatch.
      if (!object(message) || message.jsonrpc !== '2.0' || typeof message.method !== 'string'
          || Object.keys(message).some(key => !['jsonrpc', 'id', 'method', 'params'].includes(key))
          || Object.hasOwn(message, 'id') && !(typeof message.id === 'string' && message.id.length <= 128 || Number.isSafeInteger(message.id))
          || Object.hasOwn(message, 'params') && !object(message.params)) return rpcError(null, -32600, 'Invalid Request', 400);
      if (!Object.hasOwn(message, 'id') && (message.method !== 'notifications/initialized'
          || Object.keys(message.params || {}).some(key => key !== '_meta'))) return rpcError(null, -32601, 'Unsupported notification', 400);
      const phases = { initialize: 'initialize', 'tools/list': 'tools_list', 'tools/call': 'tools_call' };
      phase = Object.hasOwn(phases, message.method) ? phases[message.method] : 'protocol';
      if (phase === 'initialize') initializationProtocol = message.params?.protocolVersion;
      const toolset = createStudioToolset({ env, principal, managed, serviceFactory });
      const response = await dispatchStudioRPC({ request, message, toolset });
      if (response.status === 202) { record('protocol', 'accepted'); return protect(response); }
      const payload = await response.json();
      if (payload.error) return rpcError(payload.id, payload.error.code, payload.error.message, response.status);
      return send(payload, response.status);
    } catch (error) {
      const known = error instanceof StudioAuthError, status = known ? error.status : 503, code = known ? error.code : 'connector_unavailable';
      const headers = {};
      if (settings && [401, 403].includes(status) && ['authorization_required', 'invalid_token', 'insufficient_scope'].includes(code)) {
        headers['WWW-Authenticate'] = 'Bearer resource_metadata="' + settings.metadata + '", error="' + (status === 401 ? 'invalid_token' : 'insufficient_scope') + '"'
          + (managed ? '' : ', scope="studio:read studio:write"');
      }
      return send({ error: code }, status, headers);
    }
  } };
}
export default createStudioMCP();
