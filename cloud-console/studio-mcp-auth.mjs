/* A dedicated OAuth resource verifier. Never accepts console cookies or API keys. */
const encoder = new TextEncoder();
export class StudioAuthError extends Error {
  constructor(status, code) { super(code); this.status = status; this.code = code; }
}
function httpsURL(value, originOnly = false) {
  if (typeof value !== 'string' || value.length > 2048) throw new Error();
  const u = new URL(value);
  if (u.protocol !== 'https:' || u.username || u.password || u.hash || u.search || u.port
      || !u.hostname.includes('.') || u.hostname.endsWith('.') || /(?:^|\.)(?:local|internal|localhost)$/.test(u.hostname) || /^[\d.]+$/.test(u.hostname)
      || u.hostname.includes(':') || originOnly && value !== u.origin) throw new Error();
  return u;
}
export function studioOAuthConfig(env) {
  try {
    const resource = httpsURL(env.CONTENT_MCP_RESOURCE), issuer = httpsURL(env.CONTENT_MCP_ISSUER);
    const jwks = httpsURL(env.CONTENT_MCP_JWKS_URL);
    if (resource.pathname !== '/mcp' || resource.href !== env.CONTENT_MCP_RESOURCE
        || ![issuer.href, issuer.origin].includes(env.CONTENT_MCP_ISSUER) || jwks.href !== env.CONTENT_MCP_JWKS_URL
        || jwks.origin !== issuer.origin || env.CONTENT_MCP_AUDIENCE !== resource.href
        || typeof env.CONTENT_MCP_OWNER_SUB !== 'string' || !/^[\x21-\x7e]{1,256}$/.test(env.CONTENT_MCP_OWNER_SUB)) throw new Error();
    const origins = (env.CONTENT_MCP_ALLOWED_ORIGINS || 'https://chatgpt.com').split(',');
    if (!origins.length || origins.length > 8) throw new Error();
    for (const origin of origins) httpsURL(origin, true);
    return { resource: resource.href, origin: resource.origin, host: resource.host,
      issuer: env.CONTENT_MCP_ISSUER, jwks: jwks.href, audience: resource.href,
      ownerSub: env.CONTENT_MCP_OWNER_SUB, allowedOrigins: origins,
      metadata: resource.origin + '/.well-known/oauth-protected-resource/mcp' };
  } catch { throw new StudioAuthError(503, 'connector_not_configured'); }
}
export function validateStudioRequestTarget(request, settings) {
  const u = new URL(request.url), origin = request.headers.get('Origin'), host = request.headers.get('Host');
  if (u.origin !== settings.origin || u.search || u.username || u.password
      || host && host !== settings.host || origin && !settings.allowedOrigins.includes(origin)) {
    throw new StudioAuthError(403, 'request_origin_denied');
  }
}
function part(value) {
  if (!/^[A-Za-z0-9_-]+$/.test(value)) throw new Error();
  return Uint8Array.from(atob(value.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
}
function objectPart(value) {
  const result = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(part(value)));
  if (!result || typeof result !== 'object' || Array.isArray(result)) throw new Error();
  return result;
}
export async function limitedStudioBody(body, limit = 131072) {
  if (!body) return '';
  const reader = body.getReader(), chunks = []; let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read(); if (done) break;
      size += value.byteLength;
      if (size > limit) { await reader.cancel(); throw new StudioAuthError(413, 'request_too_large'); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(size); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
}
export function studioBearerVerifier(fetcher = fetch, clock = Date.now) {
  const cache = new Map();
  return async (request, settings) => {
    const authorization = request.headers.get('Authorization');
    if (!authorization) throw new StudioAuthError(401, 'authorization_required');
    try {
      if (!/^Bearer [A-Za-z0-9_.-]+$/i.test(authorization) || authorization.length > 16384) throw new Error();
      const token = authorization.slice(7), parts = token.split('.');
      if (parts.length !== 3) throw new Error();
      const header = objectPart(parts[0]), claims = objectPart(parts[1]), now = Math.floor(clock() / 1000);
      if (header.alg !== 'RS256' || !['at+jwt', 'JWT'].includes(header.typ)
          || typeof header.kid !== 'string' || !/^[A-Za-z0-9_.:-]{1,256}$/.test(header.kid)
          || ['crit', 'jku', 'jwk', 'x5u', 'b64'].some(k => Object.hasOwn(header, k))) throw new Error();
      const audience = typeof claims.aud === 'string' ? [claims.aud] : claims.aud;
      if (claims.iss !== settings.issuer || !Array.isArray(audience) || audience.length !== 1 || audience[0] !== settings.audience
          || typeof claims.sub !== 'string' || claims.sub !== settings.ownerSub
          || !Number.isSafeInteger(claims.exp) || claims.exp <= now
          || !Number.isSafeInteger(claims.iat) || claims.iat > now || claims.iat >= claims.exp || claims.exp - claims.iat > 3600
          || Object.hasOwn(claims, 'nbf') && (!Number.isSafeInteger(claims.nbf) || claims.nbf > now || claims.nbf >= claims.exp)
          || typeof claims.scope !== 'string' || claims.scope.length > 1024
          || !/^[\x21\x23-\x5b\x5d-\x7e]+(?: [\x21\x23-\x5b\x5d-\x7e]+)*$/.test(claims.scope)) throw new Error();
      let cached = cache.get(settings.jwks);
      if (!cached || cached.until <= clock()) {
        const response = await fetcher(settings.jwks, { redirect: 'manual', signal: AbortSignal.timeout(5000), headers: { Accept: 'application/json' } });
        if (!response.ok || !response.headers.get('content-type')?.split(';')[0].trim().match(/^application\/(?:json|jwk-set\+json)$/)) throw new Error();
        const jwks = JSON.parse(await limitedStudioBody(response.body, 65536));
        if (!Array.isArray(jwks.keys) || jwks.keys.length < 1 || jwks.keys.length > 16) throw new Error();
        cached = { keys: jwks.keys, until: clock() + 300000 }; cache.set(settings.jwks, cached);
      }
      const keys = cached.keys.filter(k => k && k.kid === header.kid && k.kty === 'RSA'
        && (!k.alg || k.alg === 'RS256') && (!k.use || k.use === 'sig')
        && (!k.key_ops || Array.isArray(k.key_ops) && k.key_ops.length === 1 && k.key_ops[0] === 'verify')
        && typeof k.n === 'string' && /^[A-Za-z0-9_-]{342,1400}$/.test(k.n)
        && typeof k.e === 'string' && /^[A-Za-z0-9_-]{1,16}$/.test(k.e)
        && !['d', 'p', 'q', 'dp', 'dq', 'qi', 'oth'].some(field => Object.hasOwn(k, field)));
      if (keys.length !== 1) throw new Error();
      const key = await crypto.subtle.importKey('jwk', keys[0], { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['verify']);
      if (key.algorithm.modulusLength < 2048 || !await crypto.subtle.verify('RSASSA-PKCS1-v1_5', key, part(parts[2]), encoder.encode(parts[0] + '.' + parts[1]))) throw new Error();
      return Object.freeze({ sub: claims.sub, scopes: Object.freeze(claims.scope.split(' ').filter(s => ['studio:read', 'studio:write', 'studio:publish'].includes(s))), producer: 'chatgpt' });
    } catch { throw new StudioAuthError(401, 'invalid_token'); }
  };
}
export function requireStudioScopes(principal, scopes) {
  if (!scopes.every(scope => principal.scopes.includes(scope))) throw new StudioAuthError(403, 'insufficient_scope');
}
