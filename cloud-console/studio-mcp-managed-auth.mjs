/* Dedicated Access owner-app policy. This does not claim OAuth scope or client verification.
   Cloudflare Managed OAuth authenticates the client at the edge; signed origin assertions
   have the same format as browser sign-in. Both paths intentionally share this app role. */
import { StudioAuthError, limitedStudioBody } from './studio-mcp-auth.mjs';

const encoder = new TextEncoder();
const authenticated = new WeakSet();
const capabilitySet = Object.freeze(['studio:read', 'studio:write']);
const publicationCapabilitySet=Object.freeze([...capabilitySet,'studio:publish']);
const fail = (status, code) => { throw new StudioAuthError(status, code); };

function origin(value) {
  const u = new URL(value);
  if (u.protocol !== 'https:' || u.origin !== value || u.port || u.username || u.password
      || !u.hostname.includes('.') || u.hostname.endsWith('.') || /(?:^|\.)(?:local|internal|localhost)$/.test(u.hostname)
      || /^[\d.]+$/.test(u.hostname) || u.hostname.includes(':')) throw new Error();
  return u;
}
export function studioManagedConfig(env) {
  try {
    if (env.CONTENT_MCP_OWNER_APP_POLICY_APPROVED !== 'true') throw new Error();
    const resource = new URL(env.CONTENT_MCP_RESOURCE), resourceOrigin = origin(resource.origin);
    if (resource.href !== env.CONTENT_MCP_RESOURCE || resource.pathname !== '/mcp' || resource.search
        || resource.hash || resource.username || resource.password || resource.port) throw new Error();
    const issuer = origin(env.CONTENT_MCP_ACCESS_ISSUER);
    if (!/^[a-z0-9-]+\.cloudflareaccess\.com$/.test(issuer.hostname)) throw new Error();
    const consoleOrigin = origin(env.CONSOLE_ORIGIN).origin;
    if (consoleOrigin === resourceOrigin.origin) throw new Error();
    const audience = env.CONTENT_MCP_ACCESS_AUD, consoleAudience = env.CONTENT_MCP_ORIGINAL_CONSOLE_AUD;
    if (!/^[a-f0-9]{64}$/.test(audience || '') || !/^[a-f0-9]{64}$/.test(consoleAudience || '')
        || audience === consoleAudience) throw new Error();
    const ownerSub = env.CONTENT_MCP_OWNER_SUB, ownerEmail = env.CONTENT_MCP_OWNER_EMAIL;
    if (typeof ownerSub !== 'string' || !/^[\x21-\x7e]{1,256}$/.test(ownerSub)
        || typeof ownerEmail !== 'string' || ownerEmail !== ownerEmail.toLowerCase()
        || !/^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,63}$/.test(ownerEmail)) throw new Error();
    // Use the exact issuer read from Access OAuth metadata. Never invent a private OAuth server.
    const oauthIssuer = origin(env.CONTENT_MCP_MANAGED_OAUTH_ISSUER).origin;
    if (![issuer.origin, resourceOrigin.origin].includes(oauthIssuer)) throw new Error();
    // The signed origin assertion is distinct from the short opaque OAuth access token.
    // Keep the original one-hour default; longer private grants require an explicit opt-in.
    const assertionLimit = env.CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS === undefined
      ? '3600' : env.CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS;
    if (typeof assertionLimit !== 'string' || !/^(?:3600|86400|604800|1209600|2592000)$/.test(assertionLimit)) throw new Error();
    const assertionMaxSeconds = Number(assertionLimit);
    const manualPublicationApproved = env.CONTENT_MANUAL_PUBLICATION_ENABLED === 'true'
      && env.CONTENT_MCP_OWNER_PUBLICATION_APPROVED === 'true';
    if (assertionMaxSeconds > 3600 && (env.CONTENT_MCP_LONG_GRANT_APPROVED !== 'true' || manualPublicationApproved)) throw new Error();
    return Object.freeze({ resource: resource.href, origin: resourceOrigin.origin, host: resourceOrigin.host,
      issuer: oauthIssuer, accessIssuer: issuer.origin, audience, ownerSub, ownerEmail,
      assertionMaxSeconds,
      jwks: issuer.origin + '/cdn-cgi/access/certs', allowedOrigins: ['https://chatgpt.com'],
      metadata: resourceOrigin.origin + '/.well-known/oauth-protected-resource/mcp',
      manualPublicationApproved });
  } catch { fail(503, 'connector_not_configured'); }
}
function decode(value) {
  if (!/^[A-Za-z0-9_-]+$/.test(value)) throw new Error();
  return Uint8Array.from(atob(value.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
}
function object(value) {
  const result = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(decode(value)));
  if (!result || typeof result !== 'object' || Array.isArray(result)) throw new Error();
  return result;
}
export function studioManagedVerifier(fetcher = fetch, clock = Date.now) {
  const cache = new Map();
  return async (request, settings, report) => {
    const record = status => { try { if (typeof report === 'function') report(status); } catch {} };
    let rejection = 'auth_format_rejected';
    const token = request.headers.get('Cf-Access-Jwt-Assertion');
    if (!token) { record('auth_missing_assertion'); fail(401, 'authorization_required'); }
    try {
      if (token.length > 16384) throw new Error();
      const parts = token.split('.');
      if (parts.length !== 3) throw new Error();
      const header = object(parts[0]), claims = object(parts[1]), now = Math.floor(clock() / 1000);
      if (header.alg !== 'RS256' || Object.hasOwn(header, 'typ') && header.typ !== 'JWT'
          || typeof header.kid !== 'string' || !/^[A-Za-z0-9_.:-]{1,256}$/.test(header.kid)
          || ['crit', 'jku', 'jwk', 'x5u', 'b64'].some(k => Object.hasOwn(header, k))) throw new Error();
      rejection = 'auth_identity_rejected';
      const audience = typeof claims.aud === 'string' ? [claims.aud] : claims.aud;
      if (claims.iss !== settings.accessIssuer || !Array.isArray(audience) || audience.length !== 1 || audience[0] !== settings.audience
          || claims.type !== 'app' || claims.sub !== settings.ownerSub || typeof claims.email !== 'string'
          || claims.email.toLowerCase() !== settings.ownerEmail) throw new Error();
      // The configured assertion lifetime remains bounded; expose only fixed names.
      // Never send claim values or a token to the private diagnostic collector.
      rejection = 'auth_exp_invalid';
      if (!Number.isSafeInteger(claims.exp)) throw new Error();
      rejection = 'auth_expired';
      if (claims.exp <= now) throw new Error();
      rejection = 'auth_iat_invalid';
      if (!Number.isSafeInteger(claims.iat)) throw new Error();
      rejection = 'auth_interval_rejected';
      if (claims.iat >= claims.exp) throw new Error();
      rejection = 'auth_iat_future';
      if (claims.iat > now) throw new Error();
      rejection = 'auth_lifetime_rejected';
      if (claims.exp - claims.iat > settings.assertionMaxSeconds) throw new Error();
      if (Object.hasOwn(claims, 'nbf')) {
        rejection = 'auth_nbf_invalid';
        if (!Number.isSafeInteger(claims.nbf) || claims.nbf >= claims.exp) throw new Error();
        rejection = 'auth_nbf_future';
        if (claims.nbf > now) throw new Error();
      }
      rejection = 'auth_jwks_unavailable';
      let cached = cache.get(settings.jwks);
      if (!cached || cached.until <= clock()) {
        const response = await fetcher(settings.jwks, { redirect: 'manual', signal: AbortSignal.timeout(5000), headers: { Accept: 'application/json' } });
        if (!response.ok || !response.headers.get('content-type')?.split(';')[0].trim().match(/^application\/(?:json|jwk-set\+json)$/)) throw new Error();
        const jwks = JSON.parse(await limitedStudioBody(response.body, 65536));
        if (!Array.isArray(jwks.keys) || jwks.keys.length < 1 || jwks.keys.length > 16) throw new Error();
        cached = { keys: jwks.keys, until: clock() + 300000 }; cache.set(settings.jwks, cached);
      }
      rejection = 'auth_signature_rejected';
      const keys = cached.keys.filter(k => k && k.kid === header.kid && k.kty === 'RSA'
        && (!k.alg || k.alg === 'RS256') && (!k.use || k.use === 'sig')
        && (!k.key_ops || Array.isArray(k.key_ops) && k.key_ops.length === 1 && k.key_ops[0] === 'verify')
        && typeof k.n === 'string' && /^[A-Za-z0-9_-]{342,1400}$/.test(k.n)
        && typeof k.e === 'string' && /^[A-Za-z0-9_-]{1,16}$/.test(k.e)
        && !['d', 'p', 'q', 'dp', 'dq', 'qi', 'oth'].some(field => Object.hasOwn(k, field)));
      if (keys.length !== 1) throw new Error();
      const key = await crypto.subtle.importKey('jwk', keys[0], { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['verify']);
      if (key.algorithm.modulusLength < 2048 || !await crypto.subtle.verify('RSASSA-PKCS1-v1_5', key, decode(parts[2]), encoder.encode(parts[0] + '.' + parts[1]))) throw new Error();
      const principal = Object.freeze({ sub: claims.sub, producer: 'chatgpt',
        authorizationSource: 'fixed_owner_app_policy', oauthScopesVerified: false, oauthClientVerified: false,
        capabilities: settings.manualPublicationApproved?publicationCapabilitySet:capabilitySet });
      authenticated.add(principal);
      return principal;
    } catch { record(rejection); fail(401, 'invalid_token'); }
  };
}
export function requireManagedCapability(principal, capability) {
  if (!authenticated.has(principal) || !publicationCapabilitySet.includes(capability)
      || !principal.capabilities.includes(capability)) fail(403, 'insufficient_scope');
}
