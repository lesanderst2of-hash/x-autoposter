/** Explicit one-time provisioning for the owner's existing account and database.
 * Official schema: https://developers.cloudflare.com/api/resources/hyperdrive/subresources/configs/methods/create/
 * This file never reads .env, creates Access/Workers, writes database credentials,
 * overwrites an existing Hyperdrive, retries a POST or logs API response bodies.
 */
import { constants } from 'node:fs';
import { lstat, open } from 'node:fs/promises';
import { isAbsolute } from 'node:path';
import { pathToFileURL } from 'node:url';

export const ACCOUNT_ID = '44ac2478ce27cab51a0ca088c4032d87';
export const CONFIG_NAME = 'x-autoposter-console-db';
const API = `https://api.cloudflare.com/client/v4/accounts/${ACCOUNT_ID}/hyperdrive/configs`;
const PROJECT = 'ytsnrwdmalcnsazczefk';
const ID = /^[a-f0-9]{32}$/;
const CODES = new Set(['database_url_invalid', 'owner_database_role_forbidden', 'cloudflare_token_invalid',
  'insecure_tls_environment', 'api_transport_failed', 'api_http_failed', 'api_response_invalid',
  'api_rejected', 'list_incomplete', 'duplicate_config_name', 'existing_config_mismatch',
  'config_not_found', 'create_unconfirmed', 'created_config_unverified', 'github_output_invalid', 'github_output_failed',
  'arguments_not_supported', 'internal_error']);

export class ProvisionError extends Error {
  constructor(code) {
    const safe = CODES.has(code) ? code : 'internal_error';
    super(safe); this.name = 'ProvisionError'; this.code = safe;
  }
}
function fail(code) { throw new ProvisionError(code); }
function plain(value) { return value && typeof value === 'object' && !Array.isArray(value); }

export function parseDatabaseOrigin(value) {
  try {
    if (typeof value !== 'string' || value.length > 8192 || /[\x00-\x20\x7f\\]/.test(value)) fail('database_url_invalid');
    const url = new URL(value);
    if (!['postgres:', 'postgresql:'].includes(url.protocol) || url.port !== '5432' || url.hash
        || url.searchParams.getAll('sslmode').length !== 1 || url.searchParams.get('sslmode') !== 'require'
        || [...url.searchParams.keys()].some(key => key !== 'sslmode')) fail('database_url_invalid');
    const host = url.hostname.toLowerCase();
    if (host.length > 253 || !/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+pooler\.supabase\.com$/.test(host)) fail('database_url_invalid');
    const user = decodeURIComponent(url.username), password = decodeURIComponent(url.password);
    const database = decodeURIComponent(url.pathname.slice(1));
    const suffix = '.' + PROJECT;
    if (!user.endsWith(suffix)) fail('database_url_invalid');
    const role = user.slice(0, -suffix.length);
    if (role.toLowerCase() === 'postgres') fail('owner_database_role_forbidden');
    if (!/^[A-Za-z_][A-Za-z0-9_]{0,62}$/.test(role) || password.length < 1 || password.length > 2048
        || /[\x00-\x1f\x7f]/.test(password) || !/^[A-Za-z_][A-Za-z0-9_-]{0,62}$/.test(database)) fail('database_url_invalid');
    return { scheme: 'postgres', host, port: 5432, database, user, password };
  } catch (error) {
    if (error instanceof ProvisionError) throw error;
    fail('database_url_invalid');
  }
}

function checkedEnvironment(env) {
  if (env.NODE_TLS_REJECT_UNAUTHORIZED === '0' || process.env.NODE_TLS_REJECT_UNAUTHORIZED === '0') fail('insecure_tls_environment');
  const token = env.CLOUDFLARE_API_TOKEN;
  if (typeof token !== 'string' || !/^[A-Za-z0-9._~+/=-]{20,4096}$/.test(token)) fail('cloudflare_token_invalid');
  return { token, origin: parseDatabaseOrigin(env.DATABASE_URL) };
}

async function responseJSON(response) {
  if (!response.ok) fail('api_http_failed');
  if (!response.headers.get('content-type')?.toLowerCase().includes('application/json') || !response.body) fail('api_response_invalid');
  const reader = response.body.getReader();
  const chunks = []; let length = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      length += value.byteLength;
      if (length > 512000) { await reader.cancel(); fail('api_response_invalid'); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(length); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  let body;
  try { body = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)); }
  catch { fail('api_response_invalid'); }
  if (!plain(body) || body.success !== true) fail('api_rejected');
  return body;
}

function client(token, fetcher) {
  return async (method, suffix = '', payload) => {
    // suffix is constructed only from our integer pagination or validated hex ID.
    const url = API + suffix;
    try {
      const response = await fetcher(url, {
        method, redirect: 'error', signal: AbortSignal.timeout(15000),
        headers: { Authorization: 'Bearer ' + token, Accept: 'application/json',
          ...(payload ? { 'Content-Type': 'application/json' } : {}) },
        ...(payload ? { body: JSON.stringify(payload) } : {}),
      });
      return await responseJSON(response);
    } catch (error) {
      if (error instanceof ProvisionError) throw error;
      fail('api_transport_failed');
    }
  };
}

async function listConfigs(request) {
  const found = [], ids = new Set();
  for (let page = 1; page <= 10; page++) {
    const body = await request('GET', `?page=${page}&per_page=100`);
    if (!Array.isArray(body.result) || body.result.length > 100) fail('api_response_invalid');
    for (const row of body.result) {
      if (!plain(row) || typeof row.id !== 'string' || !ID.test(row.id)
          || typeof row.name !== 'string' || row.name.length > 2048) fail('api_response_invalid');
      if (ids.has(row.id)) fail('list_incomplete');
      ids.add(row.id); found.push({ id: row.id, name: row.name });
    }
    if (body.result_info !== undefined) {
      const info = body.result_info;
      if (!plain(info) || info.page !== page || !Number.isSafeInteger(info.per_page)
          || info.per_page < 1 || info.per_page > 100 || info.count !== body.result.length
          || !Number.isSafeInteger(info.total_count) || info.total_count < found.length) fail('list_incomplete');
      if (page * info.per_page >= info.total_count) {
        if (found.length !== info.total_count) fail('list_incomplete');
        return found;
      }
    } else if (body.result.length < 100) return found;
  }
  fail('list_incomplete');
}

function verifyConfig(config, id, expected) {
  return plain(config) && config.id === id && config.name === CONFIG_NAME
    && config.caching?.disabled === true && config.mtls?.sslmode === 'require'
    && plain(config.origin) && ['postgres', 'postgresql'].includes(config.origin.scheme)
    && config.origin.host === expected.host && config.origin.port === expected.port
    && config.origin.user === expected.user && config.origin.database === expected.database
    && !config.integration && !Object.hasOwn(config.origin, 'service_id')
    && !Object.hasOwn(config.origin, 'access_client_id');
}

export async function provisionHyperdrive(env, { fetcher = fetch, allowCreate = false } = {}) {
  if (typeof allowCreate !== 'boolean') fail('arguments_not_supported');
  const { token, origin } = checkedEnvironment(env);
  const request = client(token, fetcher);
  const configs = await listConfigs(request);
  const matches = configs.filter(row => row.name === CONFIG_NAME);
  if (matches.length > 1) fail('duplicate_config_name');
  let id, created = false;
  if (matches.length) id = matches[0].id;
  else {
    if (!allowCreate) fail('config_not_found');
    try {
      const body = await request('POST', '', {
        name: CONFIG_NAME, origin,
        caching: { disabled: true }, mtls: { sslmode: 'require' },
      });
      if (!plain(body.result) || typeof body.result.id !== 'string' || !ID.test(body.result.id)) fail('create_unconfirmed');
      id = body.result.id; created = true;
    } catch { fail('create_unconfirmed'); }
  }
  let checked;
  try { checked = (await request('GET', '/' + id)).result; }
  catch { fail(created ? 'created_config_unverified' : 'existing_config_mismatch'); }
  if (!verifyConfig(checked, id, origin)) fail(created ? 'created_config_unverified' : 'existing_config_mismatch');
  return { hyperdrive_id: id, caching_enabled: false };
}

export async function writeGithubOutput(result, path) {
  if (typeof path !== 'string' || !isAbsolute(path) || /[\x00-\x1f\x7f]/.test(path)
      || !plain(result) || typeof result.hyperdrive_id !== 'string' || !ID.test(result.hyperdrive_id)
      || result.caching_enabled !== false) fail('github_output_invalid');
  let file;
  try {
    // Actions supplies an existing regular command file. Never truncate, create,
    // follow a link or write arbitrary caller-chosen output names/values.
    const before = await lstat(path);
    if (!before.isFile() || before.nlink !== 1) fail('github_output_invalid');
    file = await open(path, constants.O_WRONLY | constants.O_APPEND | (constants.O_NOFOLLOW || 0));
    const info = await file.stat();
    if (!info.isFile() || info.nlink !== 1) fail('github_output_invalid');
    await file.writeFile(`hyperdrive_id=${result.hyperdrive_id}\ncache_disabled=true\n`, 'utf8');
  } catch (error) {
    if (error instanceof ProvisionError) throw error;
    fail('github_output_failed');
  } finally { if (file) await file.close(); }
}

export async function main({ env = process.env, args = process.argv.slice(2), fetcher = fetch,
  stdout = process.stdout, stderr = process.stderr } = {}) {
  try {
    if (!Array.isArray(args) || args.length > 1 || args.length === 1 && args[0] !== '--apply') fail('arguments_not_supported');
    if (env.GITHUB_OUTPUT && env.GITHUB_ACTIONS !== 'true') fail('github_output_invalid');
    const result = await provisionHyperdrive(env, { fetcher, allowCreate: args[0] === '--apply' });
    if (env.GITHUB_OUTPUT) await writeGithubOutput(result, env.GITHUB_OUTPUT);
    stdout.write(JSON.stringify(result) + '\n');
    return 0;
  } catch (error) {
    const code = error instanceof ProvisionError ? error.code : 'internal_error';
    stderr.write('hyperdrive_provision_error=' + code + '\n');
    return 1;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = await main();
}
