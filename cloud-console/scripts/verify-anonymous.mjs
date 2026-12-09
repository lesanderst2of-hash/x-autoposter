/* Credential-free deployment check; do not follow redirects or read response bodies.
 * Official redirect example:
 * https://developers.cloudflare.com/pages/configuration/debugging-pages/
 * HTTPS team /cdn-cgi/access/login/<application-host>?kid=...&redirect_url=...
 */
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const LABEL = '[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?';
const CONSOLE = new RegExp(`^https://x-autoposter-console\\.${LABEL}\\.workers\\.dev$`);
const TEAM = new RegExp(`^https://${LABEL}\\.cloudflareaccess\\.com$`);
const PATHS = ['/api/overview', '/index.html', '/app.js', '/analytics', '/analytics.js', '/analytics.css', '/api/analytics', '/api/analytics/import', '/api/analytics/strategy'];
const MAX_ATTEMPTS = 5;
const RETRY_DELAY_MS = 5000;
const TOTAL_TIMEOUT_MS = 30000;
const CODES = new Set(['invalid_configuration', 'invalid_arguments', 'insecure_tls_environment', 'request_failed', 'gateway_not_verified']);

export class VerificationError extends Error {
  constructor(code, retryable = false) {
    const safe = CODES.has(code) ? code : 'request_failed'; super(safe); this.code = safe;
    this.retryable = retryable === true && ['request_failed', 'gateway_not_verified'].includes(safe);
  }
}
const fail = (code, retryable = false) => { throw new VerificationError(code, retryable); };
function configuration(env) {
  if (typeof env.console_origin !== 'string' || !CONSOLE.test(env.console_origin)
      || typeof env.team_domain !== 'string' || !TEAM.test(env.team_domain)) fail('invalid_configuration');
  if (env.NODE_TLS_REJECT_UNAUTHORIZED === '0' || process.env.NODE_TLS_REJECT_UNAUTHORIZED === '0') fail('insecure_tls_environment');
  return { console: env.console_origin, team: env.team_domain };
}
function gateway(response, settings) {
  if (response?.redirected) fail('gateway_not_verified');
  if (!response || ![302, 303].includes(response.status)) fail('gateway_not_verified', true);
  try {
    const location = response.headers.get('Location');
    if (typeof location !== 'string' || location.length > 16000 || /[\x00-\x20\x7f\\]/.test(location)) fail('gateway_not_verified');
    const target = new URL(location);
    const path = '/cdn-cgi/access/login/' + new URL(settings.console).hostname;
    if (target.origin !== settings.team || target.protocol !== 'https:' || target.username || target.password || target.hash
        || ![path, path + '/'].includes(target.pathname)) fail('gateway_not_verified');
  } catch { fail('gateway_not_verified'); }
}
function safeInspection(path, response) {
  const result = { path, status: Number.isInteger(response?.status) && response.status >= 0 && response.status <= 599 ? response.status : null,
    location_origin: null, location_path: null };
  try {
    const raw = response?.headers?.get('Location');
    if (typeof raw !== 'string' || raw.length > 16000 || /[\x00-\x20\x7f\\]/.test(raw)) return result;
    const location = new URL(raw);
    if (!['https:', 'http:'].includes(location.protocol) || location.username || location.password || location.origin.length > 300) return result;
    result.location_origin = location.origin;
    // Unknown paths may contain opaque credentials. Keep only recognizable login
    // paths and fixed routes; query strings, fragments and response bodies stay out.
    result.location_path = /^\/cdn-cgi\/access\/(?:login|authorized)(?:\/[a-z0-9-]+(?:\.[a-z0-9-]+)+)?\/?$/.test(location.pathname)
      || ['/', '/login', '/index.html', '/app.js'].includes(location.pathname) ? location.pathname : '[unrecognized]';
  } catch {}
  return result;
}
async function check(path, settings, fetcher, timeoutMs, diagnostic) {
  const controller = new AbortController(); let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => { controller.abort(); reject(new VerificationError('request_failed', true)); }, timeoutMs);
  });
  const operation = async () => {
    const response = await fetcher(settings.console + path, {
      method: 'GET', redirect: 'manual', credentials: 'omit', cache: 'no-store', signal: controller.signal,
      headers: { Accept: 'text/html', 'Cache-Control': 'no-cache' },
    });
    try {
      if (controller.signal.aborted) fail('request_failed', true);
      diagnostic(safeInspection(path, response));
      gateway(response, settings);
    }
    finally { if (response?.body?.cancel) await response.body.cancel(); }
  };
  try { await Promise.race([operation(), deadline]); }
  catch (error) { if (error instanceof VerificationError) throw error; fail('request_failed', true); }
  finally { clearTimeout(timer); controller.abort(); }
}
export async function verifyAnonymous(env, { fetcher = fetch, timeoutMs = 10000, maxAttempts = MAX_ATTEMPTS,
  retryDelayMs = RETRY_DELAY_MS, totalTimeoutMs = TOTAL_TIMEOUT_MS,
  now = () => performance.now(), wait = ms => new Promise(resolve => setTimeout(resolve, ms)), diagnostic = () => {} } = {}) {
  if (typeof fetcher !== 'function' || !Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 10000
      || !Number.isInteger(maxAttempts) || maxAttempts < 1 || maxAttempts > MAX_ATTEMPTS
      || !Number.isInteger(retryDelayMs) || retryDelayMs < 0 || retryDelayMs > RETRY_DELAY_MS
      || !Number.isInteger(totalTimeoutMs) || totalTimeoutMs < 1 || totalTimeoutMs > TOTAL_TIMEOUT_MS
      || typeof now !== 'function' || typeof wait !== 'function' || typeof diagnostic !== 'function') fail('invalid_arguments');
  const settings = configuration(env);
  let previous = -Infinity;
  const time = () => {
    const value = now();
    if (!Number.isFinite(value) || value < 0 || value < previous) fail('invalid_arguments');
    previous = value; return value;
  };
  const deadline = time() + totalTimeoutMs;
  let lastError = new VerificationError('request_failed');
  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    try {
      for (const path of PATHS) {
        const remaining = deadline - time();
        if (remaining < 1) throw lastError;
        // Re-check the environment immediately before every anonymous request.
        configuration(env);
        await check(path, settings, fetcher, Math.ceil(Math.min(timeoutMs, remaining)), diagnostic);
        if (time() >= deadline) fail('request_failed');
      }
      return { console_origin: settings.console, protected: true };
    } catch (error) {
      lastError = error instanceof VerificationError ? error : new VerificationError('request_failed', true);
      const remaining = deadline - time();
      if (!lastError.retryable || attempt === maxAttempts || remaining < 1) throw lastError;
      await wait(Math.min(retryDelayMs, remaining));
    }
  }
  throw lastError;
}
export async function main({ env = {}, args = [], fetcher = fetch, stdout = process.stdout, stderr = process.stderr, verificationOptions = {} } = {}) {
  try {
    if (!Array.isArray(args) || args.length) fail('invalid_arguments');
    const result = await verifyAnonymous(env, { ...verificationOptions, fetcher,
      diagnostic: result => stderr.write('anonymous_verification_check=' + JSON.stringify(result) + '\n') });
    stdout.write(JSON.stringify(result) + '\n'); return 0;
  } catch (error) {
    stderr.write('anonymous_verification_error=' + (error instanceof VerificationError ? error.code : 'request_failed') + '\n');
    return 1;
  }
}
if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  process.exitCode = await main({ env: process.env, args: process.argv.slice(2) });
}
