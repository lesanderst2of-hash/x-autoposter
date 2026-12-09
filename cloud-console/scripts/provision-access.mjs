import { constants } from 'node:fs';
import { lstat, open } from 'node:fs/promises';
import { isAbsolute, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

// This tool makes no requests and reads no environment variables on import.
// Run with --apply only after explicit authorization to create the owner-only app.
// Official schemas: developers.cloudflare.com/api/resources/zero_trust/subresources/access/subresources/applications/
// workers/configuration/cloudflare-access/ documents hostname-based workers.dev protection.
export const ACCOUNT_ID = '44ac2478ce27cab51a0ca088c4032d87';
export const OWNER_EMAIL = 'you@example.com';
export const APP_NAME = 'x-autoposter-console';
export const API_ORIGIN = 'https://api.cloudflare.com';
export const MAX_RESPONSE_BYTES = 2_000_000;
export const MAX_LIST_PAGES = 20;
const BASE = `/client/v4/accounts/${ACCOUNT_ID}`;
const PAGE_SIZE = 50;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const AUDIENCE = /^[A-Za-z0-9_-]{16,256}$/;
const LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const MESSAGES = Object.freeze({
  token: 'Cloudflare API token is missing or invalid.',
  tls: 'TLS certificate verification must remain enabled; the request was stopped safely.',
  args: 'Only the optional --apply argument is accepted.',
  request: 'Cloudflare API request failed safely; no write is retried.',
  denied: 'Cloudflare API denied the request; check the scoped token permissions.',
  timeout: 'Cloudflare API request timed out; no write is retried.',
  response: 'Cloudflare API returned an invalid or oversized response.',
  subdomain: 'An existing valid workers.dev subdomain is required; this tool does not register one.',
  organization: 'An existing valid Cloudflare Access organization is required.',
  pagination: 'The complete Cloudflare application or policy list could not be verified.',
  conflict: 'Access application names or hostnames conflict; no existing configuration is overwritten.',
  missing: 'The Access application is missing; authorized creation requires --apply.',
  app: 'The Access application does not match the required owner-only configuration.',
  policy: 'The authoritative Access policy is not exactly one owner-email allow policy.',
  output: 'The validated deployment outputs could not be written safely.',
  failure: 'Access provisioning failed safely.',
});

export class ProvisionError extends Error {
  constructor(code) { super(MESSAGES[code] || MESSAGES.failure); this.name = 'ProvisionError'; this.code = code; }
}
const fail = (code) => { throw new ProvisionError(code); };
const object = (value) => value && typeof value === 'object' && !Array.isArray(value);
const optionalEmpty = (value) => value === undefined || value === null || Array.isArray(value) && value.length === 0;
const optionalFalse = (value) => value === undefined || value === null || value === false;

function requireSecureTLS(env) {
  if (!object(env)) fail('args');
  if (env.NODE_TLS_REJECT_UNAUTHORIZED === '0' || process.env.NODE_TLS_REJECT_UNAUTHORIZED === '0') fail('tls');
}

function teamOrigin(raw) {
  if (typeof raw !== 'string' || raw.length > 253 || /[\x00-\x20\x7f\\]/.test(raw)) fail('organization');
  try {
    const value = new URL(raw.startsWith('https://') ? raw : `https://${raw}`);
    const prefix = value.hostname.replace(/\.cloudflareaccess\.com$/, '');
    if (value.protocol !== 'https:' || value.username || value.password || value.port || value.search || value.hash
        || value.pathname !== '/' || !value.hostname.endsWith('.cloudflareaccess.com') || !LABEL.test(prefix)) fail('organization');
    return value.origin;
  } catch { fail('organization'); }
}

async function boundedJSON(response) {
  const length = response.headers?.get('content-length');
  const mime = response.headers?.get('content-type');
  if (!mime || !/^application\/json(?:\s*;|\s*$)/i.test(mime)
      || length && (!/^\d+$/.test(length) || Number(length) > MAX_RESPONSE_BYTES)
      || !response.body?.getReader) fail('response');
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let bytes = 0, body = '';
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > MAX_RESPONSE_BYTES) { await reader.cancel(); fail('response'); }
      body += decoder.decode(value, { stream: true });
    }
    body += decoder.decode();
    const data = JSON.parse(body);
    if (!object(data) || data.success !== true || data.errors !== undefined && (!Array.isArray(data.errors) || data.errors.length)) fail('response');
    return data;
  } catch (error) {
    if (error instanceof ProvisionError) throw error;
    fail('response');
  } finally { reader.releaseLock(); }
}

function apiClient(token, fetchImpl, timeoutMs, env) {
  requireSecureTLS(env);
  if (typeof token !== 'string' || token.length < 1 || token.length > 4096 || /[^A-Za-z0-9_.~+/=-]/.test(token)) fail('token');
  if (typeof fetchImpl !== 'function' || !Number.isInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 60_000) fail('request');
  return async (path, method = 'GET', body) => {
    requireSecureTLS(env);
    // The account and TLS origin are fixed; API-returned URLs are never followed.
    if (!path.startsWith(BASE + '/') || !['GET', 'POST'].includes(method)) fail('request');
    const controller = new AbortController();
    let timer;
    const deadline = new Promise((_, reject) => {
      timer = setTimeout(() => { controller.abort(); reject(new ProvisionError('timeout')); }, timeoutMs);
    });
    const operation = async () => {
      const response = await fetchImpl(API_ORIGIN + path, {
        method, redirect: 'error', signal: controller.signal,
        headers: { Authorization: `Bearer ${token}`, Accept: 'application/json', ...(body ? { 'Content-Type': 'application/json' } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}),
      });
      if (!response || response.redirected || response.url && new URL(response.url).origin !== API_ORIGIN) fail('response');
      if (!response.ok) fail([401, 403].includes(response.status) ? 'denied' : 'request');
      return boundedJSON(response);
    };
    try { return await Promise.race([operation(), deadline]); }
    catch (error) { if (error instanceof ProvisionError) throw error; fail('request'); }
    finally { clearTimeout(timer); }
  };
}

async function completeList(request, path) {
  const records = [], ids = new Set();
  let expectedTotal;
  // Official V4PagePaginationArray advances until an empty page, even without totals.
  for (let page = 1; page <= MAX_LIST_PAGES; page++) {
    const data = await request(`${path}?page=${page}&per_page=${PAGE_SIZE}`);
    if (!Array.isArray(data.result) || data.result.length > PAGE_SIZE) fail('pagination');
    const info = data.result_info;
    if (info !== undefined) {
      if (!object(info) || info.page !== undefined && info.page !== page
          || info.per_page !== undefined && (!Number.isInteger(info.per_page) || info.per_page < 1 || info.per_page > PAGE_SIZE)
          || info.count !== undefined && info.count !== data.result.length) fail('pagination');
      if (info.total_count !== undefined) {
        if (!Number.isInteger(info.total_count) || info.total_count < 0 || info.total_count > PAGE_SIZE * MAX_LIST_PAGES
            || expectedTotal !== undefined && expectedTotal !== info.total_count) fail('pagination');
        expectedTotal = info.total_count;
      }
    }
    if (!data.result.length) {
      if (expectedTotal !== undefined && expectedTotal !== records.length) fail('pagination');
      return records;
    }
    for (const record of data.result) {
      if (!object(record) || typeof record.id !== 'string' || !UUID.test(record.id) || ids.has(record.id)) fail('pagination');
      ids.add(record.id); records.push(record);
    }
  }
  fail('pagination');
}

function addresses(app) {
  return [app.domain, ...(Array.isArray(app.self_hosted_domains) ? app.self_hosted_domains : []),
    ...(Array.isArray(app.destinations) ? app.destinations.filter(destination => destination?.type === 'public' || destination?.type === undefined).map(destination => destination?.uri) : [])]
    .filter(value => typeof value === 'string');
}
function coversHost(raw, hostname) {
  if (raw.length > 4096) return false;
  const host = raw.toLowerCase().replace(/^https?:\/\//, '').split('/')[0];
  if (host === hostname) return true;
  if (!host.includes('*')) return false;
  const pattern = host.split('*').map(part => part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('.*');
  return new RegExp(`^${pattern}$`).test(hostname);
}
function selectApp(apps, hostname) {
  const relevant = apps.filter(app => app.name === APP_NAME || addresses(app).some(value => coversHost(value, hostname)));
  if (relevant.length > 1) fail('conflict');
  if (relevant.length && (relevant[0].name !== APP_NAME || relevant[0].domain !== hostname)) fail('conflict');
  return relevant[0] || null;
}

function validateApp(app, id, hostname) {
  if (!object(app) || app.id !== id || !UUID.test(id) || app.type !== 'self_hosted' || app.name !== APP_NAME
      || app.domain !== hostname || app.session_duration !== '1h' || typeof app.aud !== 'string' || !AUDIENCE.test(app.aud)
      || !optionalFalse(app.options_preflight_bypass) || !optionalFalse(app.allow_authenticate_via_warp)) fail('app');
  if (app.self_hosted_domains !== undefined && app.self_hosted_domains !== null
      && (!Array.isArray(app.self_hosted_domains) || app.self_hosted_domains.length > 1 || app.self_hosted_domains.some(domain => domain !== hostname))) fail('app');
  if (app.destinations !== undefined && app.destinations !== null) {
    if (!Array.isArray(app.destinations) || app.destinations.length > 1
        || app.destinations.some(destination => !object(destination) || ![undefined, 'public'].includes(destination.type)
          || destination.uri !== hostname || !optionalEmpty(destination.overrides))) fail('app');
  }
  return app.aud;
}
function validatePolicies(policies) {
  if (policies.length !== 1) fail('policy');
  const policy = policies[0], rule = policy.include?.[0];
  if (policy.decision !== 'allow' || !Array.isArray(policy.include) || policy.include.length !== 1
      || !object(rule) || Object.keys(rule).length !== 1 || !object(rule.email) || Object.keys(rule.email).length !== 1
      || rule.email.email !== OWNER_EMAIL || !optionalEmpty(policy.exclude) || !optionalEmpty(policy.require)
      || policy.session_duration !== undefined && policy.session_duration !== null && policy.session_duration !== '1h') fail('policy');
}

export async function provisionAccess({ token, fetchImpl = globalThis.fetch, allowCreate = false, timeoutMs = 20_000, env = {} } = {}) {
  try {
    if (typeof allowCreate !== 'boolean') fail('args');
    const request = apiClient(token, fetchImpl, timeoutMs, env);
    const subdomain = (await request(BASE + '/workers/subdomain')).result?.subdomain;
    if (typeof subdomain !== 'string' || !LABEL.test(subdomain)) fail('subdomain');
    const hostname = `${APP_NAME}.${subdomain}.workers.dev`;
    const team = teamOrigin((await request(BASE + '/access/organizations')).result?.auth_domain);
    let app = selectApp(await completeList(request, BASE + '/access/apps'), hostname);
    if (!app) {
      if (!allowCreate) fail('missing');
      const created = await request(BASE + '/access/apps', 'POST', {
        type: 'self_hosted', name: APP_NAME, domain: hostname, session_duration: '1h', options_preflight_bypass: false,
        policies: [{ name: 'Owner only', decision: 'allow', precedence: 1, session_duration: '1h',
          include: [{ email: { email: OWNER_EMAIL } }], exclude: [], require: [] }],
      });
      const id = created.result?.id;
      if (typeof id !== 'string' || !UUID.test(id)) fail('app');
      // Re-list after creation to reject concurrent duplicate/overlapping apps.
      app = selectApp(await completeList(request, BASE + '/access/apps'), hostname);
      if (!app || app.id !== id) fail('conflict');
    }
    const authoritative = (await request(BASE + '/access/apps/' + app.id)).result;
    const aud = validateApp(authoritative, app.id, hostname);
    validatePolicies(await completeList(request, BASE + '/access/apps/' + app.id + '/policies'));
    return Object.freeze({ access_app_id: app.id, policy_aud: aud, team_domain: team, console_origin: `https://${hostname}` });
  } catch (error) { if (error instanceof ProvisionError) throw error; fail('failure'); }
}

export function outputLines(result) {
  if (!object(result) || Object.keys(result).length !== 4 || !UUID.test(result.access_app_id || '')
      || !AUDIENCE.test(result.policy_aud || '') || teamOrigin(result.team_domain) !== result.team_domain
      || !new RegExp(`^https://${APP_NAME}\\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.workers\\.dev$`).test(result.console_origin || '')) fail('output');
  return ['access_app_id', 'policy_aud', 'team_domain', 'console_origin'].map(key => `${key}=${result[key]}\n`).join('');
}

async function prepareGithubOutput(env) {
  const path = env.GITHUB_OUTPUT;
  if (path === undefined) return null;
  if (env.GITHUB_ACTIONS !== 'true' || typeof path !== 'string' || !isAbsolute(path)
      || path.length > 4096 || /[\x00-\x1f\x7f]/.test(path) || !constants.O_NOFOLLOW) fail('output');
  let file;
  try {
    const before = await lstat(path);
    if (!before.isFile() || before.nlink !== 1) fail('output');
    // Keep this descriptor open across API verification. Never create, truncate or
    // follow links. NONBLOCK also prevents a raced FIFO replacement from hanging.
    file = await open(path, constants.O_WRONLY | constants.O_APPEND | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const after = await file.stat();
    if (!after.isFile() || after.nlink !== 1 || after.dev !== before.dev || after.ino !== before.ino) fail('output');
    return file;
  } catch {
    if (file) { try { await file.close(); } catch {} }
    fail('output');
  }
}

export async function runCli({ argv = [], env = {}, fetchImpl = globalThis.fetch,
  stdout = value => process.stdout.write(value), stderr = value => process.stderr.write(value) } = {}) {
  let outputFile;
  try {
    if (!Array.isArray(argv) || argv.length > 1 || argv.length && argv[0] !== '--apply') fail('args');
    requireSecureTLS(env);
    // Reject unsafe command-file context/path before transmitting the API token.
    outputFile = await prepareGithubOutput(env);
    const result = await provisionAccess({ token: env.CLOUDFLARE_API_TOKEN, fetchImpl, allowCreate: argv[0] === '--apply', env });
    const lines = outputLines(result);
    if (outputFile) {
      try {
        const info = await outputFile.stat();
        if (!info.isFile() || info.nlink !== 1) fail('output');
        await outputFile.writeFile(lines, 'utf8');
        await outputFile.close(); outputFile = null;
      } catch { fail('output'); }
    }
    stdout(lines);
    return 0;
  } catch (error) {
    stderr((error instanceof ProvisionError ? error.message : MESSAGES.failure) + '\n');
    return 1;
  } finally { if (outputFile) { try { await outputFile.close(); } catch {} } }
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  process.exitCode = await runCli({ argv: process.argv.slice(2), env: process.env });
}
