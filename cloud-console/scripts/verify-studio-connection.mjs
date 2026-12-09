#!/usr/bin/env node
/* Anonymous diagnostics only. Never reads credentials or calls tools/list/tools/call.
 * MCP 2025-11-25: basic/authorization (RFC 9728 discovery) and basic/transports.
 * A ready result proves only the observed anonymous discovery/challenge contract.
 */
import { pathToFileURL } from 'node:url';

const METADATA_PATHS = ['/.well-known/oauth-protected-resource/mcp', '/.well-known/oauth-protected-resource'];
// Cloudflare documents this exact same-origin discovery URL. Fetch it only when
// the observed 401 challenge selects it, not as another speculative endpoint.
const CLOUDFLARE_METADATA_PATH = '/.well-known/cloudflare-access-protected-resource/';
const PROTOCOL_VERSION = '2025-11-25';
const KNOWN_SERVICE_ERRORS = new Set(['connector_disabled', 'connector_not_configured', 'connector_unavailable']);
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);

function httpsURL(value) {
  if (typeof value !== 'string' || value.length > 2048) throw new Error('invalid_url');
  const url = new URL(value);
  if (url.protocol !== 'https:' || url.username || url.password || url.port || url.search || url.hash
      || !url.hostname.includes('.') || url.hostname.endsWith('.') || url.hostname.includes(':')
      || /^[\d.]+$/.test(url.hostname) || /(?:^|\.)(?:localhost|local|internal)$/.test(url.hostname)
      || !url.hostname.split('.').every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))
      || value !== (url.pathname === '/' && value === url.origin ? url.origin : url.href)) throw new Error('invalid_url');
  return url;
}

export function validateStudioResource(value) {
  const url = httpsURL(value);
  if (url.pathname !== '/mcp') throw new Error('invalid_resource');
  return url;
}

function safeMetadataPath(target, origin) {
  // Anonymous discovery only: follow one exact same-origin public .well-known URL.
  // Never send credentials, follow redirects or use query-bearing challenge URLs.
  if (typeof target !== 'string') return null;
  try {
    const u = new URL(target);
    if (u.href !== target || u.origin !== origin || u.username || u.password || u.port || u.search || u.hash
      || u.pathname.length > 128 || !/^\/\.well-known\/[a-z0-9-]+(?:\/[a-z0-9-]+){0,3}\/?$/.test(u.pathname)) return null;
    return u.pathname;
  } catch { return null; }
}

function parseBearerChallenge(value) {
  if (typeof value !== 'string' || value.length > 8192) return null;
  const start = value.match(/^\s*Bearer\s+([\s\S]*)$/i);
  if (!start) return null;
  let rest = start[1];
  const params = new Map();
  while (rest.trim()) {
    // Conservatively reject duplicate parameters and unrecognized/multiple schemes.
    const match = rest.trimStart().match(/^([A-Za-z][A-Za-z0-9_-]*)\s*=\s*(?:"((?:[^"\\\r\n]|\\[\x20-\x7e])*)"|([!#$%&'*+\-.^_`|~0-9A-Za-z]+))\s*(?:,|$)/);
    if (!match) return null;
    const key = match[1].toLowerCase();
    if (params.has(key)) return null;
    params.set(key, match[2] === undefined ? match[3] : match[2].replace(/\\([\x20-\x7e])/g, '$1'));
    rest = rest.trimStart().slice(match[0].length);
  }
  return params.get('resource_metadata') || null;
}

class ProbeError extends Error {
  constructor(code) { super(code); this.code = code; }
}

async function readLimited(body, limit, signal) {
  if (!body) return '';
  const reader = body.getReader(), chunks = [];
  let size = 0;
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  try {
    for (;;) {
      if (signal.aborted) throw new ProbeError('timeout');
      const { done, value } = await reader.read();
      if (signal.aborted) throw new ProbeError('timeout');
      if (done) break;
      size += value.byteLength;
      if (size > limit) { cancel(); throw new ProbeError('response_too_large'); }
      chunks.push(value);
    }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
    try { return new TextDecoder('utf-8', { fatal: true }).decode(bytes); }
    catch { throw new ProbeError('invalid_json'); }
  } finally {
    signal.removeEventListener('abort', cancel);
    reader.releaseLock();
  }
}

async function requestJSON(url, init, { fetcher, timeoutMs, maxBodyBytes }) {
  const controller = new AbortController();
  let timer, httpStatus = null;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => { controller.abort(); reject(new ProbeError('timeout')); }, timeoutMs);
  });
  try {
    return await Promise.race([deadline, (async () => {
      const response = await fetcher(url, {
        ...init, redirect: 'manual', credentials: 'omit', cache: 'no-store', signal: controller.signal,
      });
      httpStatus = response.status;
      const base = { httpStatus, challenge: response.headers.get('WWW-Authenticate') };
      const cancel = () => { if (response.body) void response.body.cancel().catch(() => {}); };
      if (httpStatus >= 300 && httpStatus < 400) { cancel(); return { ...base, kind: 'redirect' }; }
      // RFC 9728 discovery uses the 401 header, not the error body's format.
      // Do not consume a login page, empty JSON body, or a streaming error body.
      if (httpStatus === 401) { cancel(); return { ...base, kind: 'auth_challenge' }; }
      const media = (response.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
      if (media !== 'application/json' && !/^application\/[a-z0-9.+-]+\+json$/.test(media)) {
        cancel();
        return { ...base, kind: media === 'text/event-stream' ? 'event_stream' : 'non_json' };
      }
      const length = response.headers.get('Content-Length');
      if (length && /^\d+$/.test(length) && Number(length) > maxBodyBytes) {
        cancel(); throw new ProbeError('response_too_large');
      }
      const text = await readLimited(response.body, maxBodyBytes, controller.signal);
      let payload;
      try { payload = JSON.parse(text); } catch { throw new ProbeError('invalid_json'); }
      return { ...base, kind: 'json', payload };
    })()]);
  } catch (error) {
    const code = error instanceof ProbeError ? error.code : controller.signal.aborted ? 'timeout' : 'network_error';
    return { kind: 'failure', code, httpStatus };
  } finally { clearTimeout(timer); }
}

function observation(response) {
  const base = { http_status: response.httpStatus };
  if (response.kind === 'failure') return { ...base, status: ['timeout', 'network_error'].includes(response.code) ? 'unknown' : 'blocked', reason: response.code };
  if (response.kind === 'redirect') return { ...base, status: 'blocked', reason: 'browser_redirect_not_followed' };
  if (response.httpStatus !== 200) {
    const service = object(response.payload) && KNOWN_SERVICE_ERRORS.has(response.payload.error) ? response.payload.error : undefined;
    return { ...base, status: 'blocked', reason: service || 'http_error' };
  }
  if (response.kind !== 'json') return { ...base, status: 'blocked', reason: 'metadata_is_not_json' };
  return { ...base, status: 'ready', reason: 'metadata_received' };
}

function resourceBinding(value, resource) {
  try {
    const declared = httpsURL(value), expected = new URL(resource);
    if (declared.origin !== expected.origin || !['/', '/mcp'].includes(declared.pathname)) throw new Error();
    return { declared_resource: value, resource_binding: value === resource ? 'exact'
      : declared.pathname === '/' ? 'same_origin_parent' : 'mismatch' };
  } catch { return { resource_binding: 'mismatch' }; }
}

function inspectMetadata(response, path, resource, expectedIssuer) {
  let result = { path, ...observation(response) };
  if (result.status !== 'ready') return { result, issuers: null };
  const data = response.payload;
  result = { ...result, ...resourceBinding(object(data) ? data.resource : undefined, resource) };
  if (result.resource_binding === 'mismatch') return { result: { ...result, status: 'blocked', reason: 'resource_mismatch' }, issuers: null };
  if (!Array.isArray(data.authorization_servers) || data.authorization_servers.length < 1 || data.authorization_servers.length > 16) {
    return { result: { ...result, status: 'blocked', reason: 'invalid_authorization_servers' }, issuers: null };
  }
  try { for (const issuer of data.authorization_servers) httpsURL(issuer); }
  catch { return { result: { ...result, status: 'blocked', reason: 'invalid_authorization_servers' }, issuers: null }; }
  const issuers = [...new Set(data.authorization_servers)].sort();
  if (expectedIssuer && !issuers.includes(expectedIssuer)) return { result: { ...result, status: 'blocked', reason: 'issuer_mismatch' }, issuers };
  if (data.bearer_methods_supported !== undefined && (!Array.isArray(data.bearer_methods_supported)
      || !data.bearer_methods_supported.includes('header'))) {
    return { result: { ...result, status: 'blocked', reason: 'header_bearer_not_supported' }, issuers };
  }
  const parent = result.resource_binding === 'same_origin_parent';
  return { result: { ...result, status: parent ? 'unknown' : 'ready', reason: parent
    ? 'provider_parent_resource_client_compatibility_unverified' : 'resource_metadata_valid', authorization_server_count: issuers.length }, issuers };
}

// Report only fixed challenge-header classifications. Never persist header values,
// authorization URLs, realm text, tokens, redirects or response bodies.
function challengeHeaderShape(header, origin) {
  if (typeof header !== 'string' || !header) return { present: false };
  if (header.length > 8192) return { present: true, format: 'oversized' };
  const schemeMatch = header.match(/^\s*([A-Za-z][A-Za-z0-9_-]*)\b/);
  const scheme = schemeMatch?.[1]?.toLowerCase() === 'bearer' ? 'bearer' : 'other';
  const keys = ['realm', 'error', 'error_description', 'resource_metadata', 'scope', 'authorization_uri']
    .filter(key => new RegExp('(?:^|[,\\s])' + key + '\\s*=', 'i').test(header));
  const metadata = header.match(/(?:^|[,\s])resource_metadata\s*=\s*"([^"\r\n]{1,2048})"/i)?.[1];
  const paths = ['/.well-known/oauth-protected-resource/mcp', '/.well-known/oauth-protected-resource',
    '/.well-known/cloudflare-access-protected-resource/'];
  const parsedMetadata = (() => { try { return metadata ? new URL(metadata) : null; } catch { return null; } })();
  const metadataClass = !metadata ? (keys.includes('resource_metadata') ? 'unparsed' : 'absent')
    : paths.some(path => metadata === origin + path) ? 'expected_same_origin'
      : metadata.startsWith(origin + '/.well-known/') ? 'different_same_origin_path' : 'other_or_invalid';
  return { present: true, scheme, keys, metadata_class: metadataClass,
    metadata_has_query: Boolean(parsedMetadata?.search), metadata_has_fragment: Boolean(parsedMetadata?.hash),
    multiple_bearer_schemes: /,\s*Bearer\s+/i.test(header) };
}

function inspectInitialize(response, resource) {
  const base = { http_status: response.httpStatus,
    ...(response.httpStatus === 401 ? { challenge_header: challengeHeaderShape(response.challenge, resource.origin) } : {}) };
  if (response.kind === 'failure' || response.kind === 'redirect') return observation(response);
  if (response.httpStatus === 401) {
    const target = parseBearerChallenge(response.challenge);
    if (!target) return { ...base, status: 'unknown', reason: 'bearer_metadata_challenge_unverified' };
    const path = safeMetadataPath(target, resource.origin);
    // Never fetch arbitrary challenge URLs, even if HTTPS. A full MCP client may
    // support other metadata locations; this narrow probe reports them as unverified.
    if (!path) return { ...base, status: 'unknown', reason: 'challenge_metadata_outside_probe_scope' };
    return { ...base, status: 'ready', reason: 'oauth_metadata_challenge', resource_metadata_path: path };
  }
  if (response.httpStatus === 200) {
    const data = response.payload;
    const initialized = response.kind === 'json' && object(data) && data.jsonrpc === '2.0'
      && data.id === 'connection-probe' && object(data.result) && typeof data.result.protocolVersion === 'string'
      && object(data.result.capabilities) && object(data.result.serverInfo);
    return { ...base, status: 'unknown', reason: initialized ? 'anonymous_initialize_oauth_unverified'
      : response.kind === 'event_stream' ? 'anonymous_stream_oauth_unverified' : 'unexpected_initialize_response' };
  }
  return observation(response);
}

const baseReport = () => ({
  schema_version: 1,
  scope: 'anonymous_oauth_discovery_only',
  chatgpt_connection: 'unverified',
  authenticated: false,
  tools_list: 'not_attempted',
  business_operations: 'not_attempted',
});

export async function probeStudioConnection({ resourceUrl, expectedIssuer, fetcher = globalThis.fetch, timeoutMs = 5000, maxBodyBytes = 65536 } = {}) {
  let resource;
  try {
    resource = validateStudioResource(resourceUrl);
    if (expectedIssuer !== undefined) httpsURL(expectedIssuer);
    if (typeof fetcher !== 'function' || !Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 30000
        || !Number.isSafeInteger(maxBodyBytes) || maxBodyBytes < 1 || maxBodyBytes > 1048576) throw new Error();
  } catch {
    // Do not echo malformed URLs, flags, environment values, or exception messages.
    return { ...baseReport(), status: 'blocked', reason: 'invalid_probe_configuration', checks: {} };
  }
  const settings = { fetcher, timeoutMs, maxBodyBytes };
  const requests = [
    ...METADATA_PATHS.map(path => requestJSON(resource.origin + path, { method: 'GET', headers: { Accept: 'application/json' } }, settings)),
    requestJSON(resource.href, { method: 'POST', headers: { Accept: 'application/json, text/event-stream', 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 'connection-probe', method: 'initialize', params: {
        protocolVersion: PROTOCOL_VERSION, capabilities: {}, clientInfo: { name: 'x-studio-anonymous-probe', version: '1.0.0' },
      } }) }, settings),
  ];
  const responses = await Promise.all(requests);
  const documents = METADATA_PATHS.map((path, index) => inspectMetadata(responses[index], path, resource.href, expectedIssuer));
  const challenge = inspectInitialize(responses[2], resource);
  if (challenge.resource_metadata_path && !METADATA_PATHS.includes(challenge.resource_metadata_path)) {
    const response = await requestJSON(resource.origin + challenge.resource_metadata_path,
      { method: 'GET', headers: { Accept: 'application/json' } }, settings);
    documents.push(inspectMetadata(response, challenge.resource_metadata_path, resource.href, expectedIssuer));
  }
  const matching = documents.find(doc => doc.result.path === challenge.resource_metadata_path);
  const valid = documents.filter(doc => doc.result.status === 'ready');
  // The challenge selects the authoritative document. Other metadata paths may
  // describe different resources on this host (RFC 9728 section 3.1); they must
  // neither veto this selection nor rescue a failed selected resource binding.
  const discoveryStatus = matching ? matching.result.status
    : valid.length ? 'ready' : documents.some(doc => doc.result.status === 'unknown') ? 'unknown' : 'blocked';
  const discoveryReason = matching ? matching.result.reason : valid.length ? 'standard_metadata_available' : 'metadata_not_verified';
  const status = challenge.status === 'blocked' || matching?.result.status === 'blocked' ? 'blocked'
    : challenge.status === 'ready' && matching?.result.status === 'ready' ? 'ready' : 'unknown';
  const reason = challenge.status === 'blocked' ? challenge.reason : matching ? matching.result.reason : challenge.reason;
  const binding = matching?.result.resource_binding;
  const selectedIssuerMatch = expectedIssuer && matching?.issuers ? matching.issuers.includes(expectedIssuer) : null;
  return {
    ...baseReport(), status, reason, resource: resource.href,
    resource_metadata_path: matching?.result.path || null,
    ...(binding ? { resource_binding: binding } : {}),
    ...(matching?.result.declared_resource ? { declared_resource: matching.result.declared_resource } : {}),
    checks: {
      discovery: { status: discoveryStatus, reason: discoveryReason, resource_metadata_path: matching?.result.path || null,
        documents: documents.map(doc => ({ ...doc.result, used_for_readiness: doc === matching })) },
      auth_challenge: challenge,
      issuer: {
        metadata_consistency: selectedIssuerMatch === false ? 'failed' : matching?.issuers ? 'consistent' : 'unverified',
        expected_issuer_match: selectedIssuerMatch,
        authorization_server_metadata: 'not_fetched',
      },
    },
    next_step: status === 'ready' ? 'complete_oauth_refresh_plugin_and_verify_tools_in_chatgpt'
      : status === 'blocked' ? 'inspect_reported_endpoint_or_oauth_configuration' : 'resolve_unknown_checks_without_assuming_service_failure',
    limitations: ['No OAuth login or token validation was performed.', 'No ChatGPT tool discovery or business operation was performed.'],
  };
}

export async function runCLI(args, { fetcher = globalThis.fetch, env = process.env, write = text => process.stdout.write(text) } = {}) {
  let options;
  try {
    options = {};
    const names = new Map([['--resource', 'resourceUrl'], ['--expected-issuer', 'expectedIssuer'], ['--timeout-ms', 'timeoutMs']]);
    for (let index = 0; index < args.length; index += 2) {
      const name = names.get(args[index]);
      if (!name || Object.hasOwn(options, name) || index + 1 >= args.length) throw new Error();
      options[name] = args[index + 1];
    }
    if (!Object.hasOwn(options, 'resourceUrl')) options.resourceUrl = env.CONTENT_MCP_RESOURCE;
    if (options.timeoutMs !== undefined) {
      if (!/^\d+$/.test(options.timeoutMs)) throw new Error();
      options.timeoutMs = Number(options.timeoutMs);
    }
  } catch {
    write(JSON.stringify({ ...baseReport(), status: 'blocked', reason: 'invalid_arguments', checks: {} }) + '\n');
    return 2;
  }
  const report = await probeStudioConnection({ ...options, fetcher });
  write(JSON.stringify(report) + '\n');
  return report.reason === 'invalid_probe_configuration' ? 2 : report.status === 'ready' ? 0 : report.status === 'blocked' ? 1 : 2;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = await runCLI(process.argv.slice(2));
}
