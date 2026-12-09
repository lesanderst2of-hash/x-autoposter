#!/usr/bin/env node
/* Read-only configuration audit. No Worker invocation, database connection, or mutation.
 * API contracts (reviewed 2026-10-25):
 * https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/script_and_version_settings/methods/get/
 * https://developers.cloudflare.com/api/resources/workers/subresources/scripts/methods/list/
 * https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/subdomain/methods/get/
 * https://developers.cloudflare.com/api/resources/workers/subresources/subdomains/methods/get/
 * https://developers.cloudflare.com/api/resources/zero_trust/subresources/access/subresources/applications/methods/list/
 * https://developers.cloudflare.com/api/resources/zero_trust/subresources/access/subresources/applications/subresources/policies/methods/list/
 * https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/managed-oauth/
 * https://developers.cloudflare.com/api/resources/hyperdrive/subresources/configs/methods/get/
 */
import { pathToFileURL } from 'node:url';
import { studioManagedConfig } from '../studio-mcp-managed-auth.mjs';
import { studioOAuthConfig } from '../studio-mcp-auth.mjs';

export const STUDIO_AUDIT_ACCOUNT_ID = '44ac2478ce27cab51a0ca088c4032d87';
const API_ROOT = `https://api.cloudflare.com/client/v4/accounts/${STUDIO_AUDIT_ACCOUNT_ID}`;
const PREFERRED_WORKER = 'x-content-studio-mcp';
const CONSOLE_WORKER = 'x-autoposter-console';
const MAX_PAGES = 3, PAGE_SIZE = 100, MAX_REQUESTS = 20, MAX_WORKERS = 200, MAX_CANDIDATES = 5;
const SCRIPT_NAME = /^[a-z0-9][a-z0-9_-]{0,62}$/;
const HEX_ID = /^[a-f0-9]{32}$/;
const APP_ID = /^[a-f0-9]{32}$|^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const AUDIENCE = /^[a-f0-9]{64}$/;
const SAFE_FIELDS = new Set([
  'CONTENT_MCP_ENABLED', 'CONTENT_MCP_AUTH_MODE', 'CONTENT_MCP_RESOURCE',
  'CONTENT_MCP_OWNER_APP_POLICY_APPROVED', 'CONTENT_MCP_ACCESS_ISSUER',
  'CONTENT_MCP_MANAGED_OAUTH_ISSUER', 'CONTENT_MCP_ACCESS_AUD',
  'CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS', 'CONTENT_MCP_LONG_GRANT_APPROVED',
  'CONTENT_MANUAL_PUBLICATION_ENABLED', 'CONTENT_MCP_OWNER_PUBLICATION_APPROVED',
  'CONTENT_MCP_ORIGINAL_CONSOLE_AUD', 'CONTENT_MCP_OWNER_SUB', 'CONTENT_MCP_OWNER_EMAIL',
  'CONTENT_MCP_AUDIENCE', 'CONTENT_MCP_ISSUER', 'CONTENT_MCP_JWKS_URL',
  'CONTENT_MCP_ALLOWED_ORIGINS', 'CONTENT_WORKBENCH_ENABLED',
  'HYPERDRIVE_CACHE_DISABLED', 'CONSOLE_ORIGIN',
]);
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);

class AuditError extends Error {
  constructor(code, status) { super(code); this.code = code; this.status = status; }
}

function safeURL(value, kind) {
  try {
    if (typeof value !== 'string' || value.length > 2048) return null;
    const u = new URL(value);
    if (u.protocol !== 'https:' || u.username || u.password || u.port || u.search || u.hash
        || !u.hostname.includes('.') || u.hostname.endsWith('.') || u.hostname.includes(':')
        || /^[\d.]+$/.test(u.hostname) || /(?:^|\.)(?:local|internal|localhost)$/.test(u.hostname)) return null;
    if (kind === 'resource' && (u.pathname !== '/mcp' || u.href !== value)) return null;
    if (kind === 'origin' && u.origin !== value) return null;
    if (kind === 'issuer' && value !== u.href && value !== u.origin) return null;
    return u;
  } catch { return null; }
}

function extractSettings(settings) {
  if (!object(settings) || !Array.isArray(settings.bindings) || settings.bindings.length > 256) {
    throw new AuditError('invalid_binding_metadata');
  }
  const env = Object.create(null), hyperdrives = [];
  for (const binding of settings.bindings) {
    // Never inspect secret binding names or values. Only explicit plain-text config is used.
    if (!object(binding)) continue;
    if (binding.type === 'plain_text' && SAFE_FIELDS.has(binding.name)) {
      if (Object.hasOwn(env, binding.name) || typeof binding.text !== 'string' || binding.text.length > 4096) {
        throw new AuditError('invalid_binding_metadata');
      }
      env[binding.name] = binding.text;
    } else if (binding.type === 'hyperdrive' && binding.name === 'HYPERDRIVE') {
      if (typeof binding.id !== 'string' || !HEX_ID.test(binding.id)) throw new AuditError('invalid_hyperdrive_binding');
      hyperdrives.push(binding.id);
    }
  }
  if (hyperdrives.length > 1) throw new AuditError('duplicate_hyperdrive_binding');
  return { env, hyperdrive: hyperdrives[0] || null };
}

async function readJSON(response, limit) {
  const length = response.headers.get('content-length');
  if (length !== null && /^\d+$/.test(length) && Number(length) > limit) {
    await response.body?.cancel().catch(() => {});
    throw new AuditError('response_too_large');
  }
  if (response.headers.get('content-type')?.split(';')[0].trim() !== 'application/json' || !response.body) {
    await response.body?.cancel().catch(() => {});
    throw new AuditError('invalid_api_response');
  }
  const reader = response.body.getReader(), chunks = []; let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) { await reader.cancel(); throw new AuditError('response_too_large'); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(size); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  try { return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)); }
  catch { throw new AuditError('invalid_api_response'); }
}

function apiClient(token, fetchImpl, timeoutMs, maxResponseBytes) {
  let requests = 0;
  async function get(path, query = {}) {
    if (++requests > MAX_REQUESTS) throw new AuditError('request_limit');
    // The API target and method cannot be supplied by configuration or API responses.
    if (!/^\/(?:workers\/(?:scripts(?:\/[a-z0-9_-]+\/(?:settings|subdomain))?|subdomain)|access\/apps(?:\/[a-f0-9-]+(?:\/policies)?)?|hyperdrive\/configs\/[a-f0-9]{32})$/.test(path)) {
      throw new AuditError('invalid_api_target');
    }
    const url = new URL(API_ROOT + path);
    for (const [key, value] of Object.entries(query)) {
      if (!['aud', 'page', 'per_page'].includes(key)) throw new AuditError('invalid_api_target');
      url.searchParams.set(key, String(value));
    }
    const controller = new AbortController(); let timer;
    try {
      const operation = (async () => {
        const response = await fetchImpl(url.href, {
          method: 'GET', redirect: 'manual', credentials: 'omit', cache: 'no-store',
          signal: controller.signal, headers: { Authorization: `Bearer ${token}`, Accept: 'application/json' },
        });
        if (response.status >= 300 && response.status < 400) {
          await response.body?.cancel().catch(() => {});
          throw new AuditError('redirect_refused', response.status);
        }
        if (!response.ok) {
          await response.body?.cancel().catch(() => {});
          const code = response.status === 401 ? 'authentication_failed' : response.status === 403 ? 'permission_denied'
            : response.status === 404 ? 'not_found' : response.status === 429 ? 'rate_limited' : 'http_error';
          throw new AuditError(code, response.status);
        }
        const envelope = await readJSON(response, maxResponseBytes);
        if (!object(envelope) || envelope.success !== true || !Object.hasOwn(envelope, 'result')) {
          throw new AuditError('api_rejected', response.status);
        }
        return envelope;
      })();
      const deadline = new Promise((_, reject) => {
        timer = setTimeout(() => { controller.abort(); reject(new AuditError('timeout')); }, timeoutMs);
      });
      return await Promise.race([operation, deadline]);
    } catch (error) {
      if (error instanceof AuditError) throw error;
      throw new AuditError(controller.signal.aborted ? 'timeout' : 'network_error');
    } finally { clearTimeout(timer); }
  }
  async function list(path, query = {}) {
    const items = [];
    for (let page = 1; page <= MAX_PAGES; page++) {
      const result = await get(path, { ...query, page, per_page: PAGE_SIZE });
      if (!Array.isArray(result.result) || result.result.length > PAGE_SIZE) throw new AuditError('invalid_api_response');
      items.push(...result.result);
      const info = result.result_info;
      if (object(info)) {
        if (info.page !== undefined && info.page !== page) throw new AuditError('invalid_pagination');
        if (Number.isSafeInteger(info.total_pages) && info.total_pages >= page) {
          if (info.total_pages === page) return items;
          continue;
        }
        if (Number.isSafeInteger(info.total_count) && info.total_count >= items.length) {
          if (info.total_count === items.length) return items;
          continue;
        }
      }
      if (result.result.length < PAGE_SIZE) return items;
    }
    throw new AuditError('pagination_limit');
  }
  return { get, list };
}

function durationSeconds(value) {
  if (typeof value !== 'string' || value.length > 64 || !/^(?:\d+(?:\.\d+)?(?:ms|s|m|h))+$/.test(value)) return null;
  const units = { ms: 0.001, s: 1, m: 60, h: 3600 }; let seconds = 0;
  for (const match of value.matchAll(/(\d+(?:\.\d+)?)(ms|s|m|h)/g)) seconds += Number(match[1]) * units[match[2]];
  return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
}

function ownerPolicyStatus(policies, owner) {
  if (!policies.length) return ['block', 'owner_allow_policy_missing'];
  let allows = 0, uncertain = false;
  const exactOwner = rule => object(rule) && Object.keys(rule).length === 1 && object(rule.email)
    && Object.keys(rule.email).length === 1 && typeof rule.email.email === 'string'
    && rule.email.email.toLowerCase() === owner;
  for (const policy of policies) {
    if (!object(policy)) { uncertain = true; continue; }
    if (['bypass', 'non_identity'].includes(policy.decision)) return ['block', 'access_bypass_or_service_auth_present'];
    if (policy.decision === 'deny') continue;
    if (policy.decision !== 'allow') { uncertain = true; continue; }
    allows++;
    if (!Array.isArray(policy.include) || !policy.include.length) return ['block', 'owner_allow_policy_invalid'];
    const requires = policy.require || [], excludes = policy.exclude || [];
    if (!Array.isArray(requires) || !Array.isArray(excludes)) { uncertain = true; continue; }
    if (excludes.some(rule => exactOwner(rule) || object(rule) && Object.hasOwn(rule, 'everyone'))) {
      return ['block', 'owner_excluded_by_policy'];
    }
    // Include is OR; an exact owner Require rule can narrow a broader Include.
    if (requires.some(exactOwner) || policy.include.every(exactOwner)) continue;
    if (policy.include.some(rule => object(rule) && (Object.hasOwn(rule, 'everyone')
        || Object.hasOwn(rule, 'email_domain') || Object.hasOwn(rule, 'email')))) {
      return ['block', 'allow_policy_not_owner_only'];
    }
    uncertain = true; // Groups and other selectors need separate resolution, not guesses.
  }
  return !allows ? ['block', 'owner_allow_policy_missing'] : uncertain
    ? ['unknown', 'owner_policy_contains_unresolved_selectors'] : ['pass', 'owner_only_allow_policies_verified'];
}

function appHostStatus(app, resourceHost, consoleHost) {
  let destinations;
  if (Array.isArray(app.destinations)) {
    if (app.destinations.some(d => !object(d) || d.type !== 'public' || typeof d.uri !== 'string')) {
      return ['unknown', 'non_public_access_destination_requires_review'];
    }
    if (app.destinations.some(d => Array.isArray(d.overrides) && d.overrides.length)) {
      return ['unknown', 'access_destination_overrides_require_review'];
    }
    destinations = app.destinations.map(d => d.uri);
  } else if (Array.isArray(app.self_hosted_domains) && app.self_hosted_domains.length) {
    destinations = app.self_hosted_domains;
  } else if (typeof app.domain === 'string') destinations = [app.domain];
  else return ['unknown', 'access_hostname_not_returned'];
  if (!destinations.length || destinations.some(d => typeof d !== 'string')) return ['unknown', 'access_hostname_not_returned'];
  if (destinations.some(d => d.includes('*'))) return ['block', 'access_wildcard_host_or_path_present'];
  const normalized = destinations.map(d => d.endsWith('/') ? d.slice(0, -1) : d);
  if (normalized.includes(consoleHost)) return ['block', 'mcp_access_app_also_covers_console'];
  if (!normalized.includes(resourceHost)) return ['block', 'access_does_not_cover_full_mcp_hostname'];
  if (normalized.some(d => d !== resourceHost)) return ['block', 'mcp_access_app_has_other_destinations'];
  return ['pass', 'dedicated_mcp_hostname_verified'];
}

/** status is configuration readiness, never proof of ChatGPT tool import or real publication. */
export async function inspectStudioConnection({
  token, fetchImpl = globalThis.fetch, timeoutMs = 5000, maxResponseBytes = 524288,
} = {}) {
  const report = {
    schema_version: 1, read_only: true, account_id: STUDIO_AUDIT_ACCOUNT_ID,
    worker_name: null, worker_candidates: [], resource_url: null, oauth_issuer: null,
    auth_mode: 'unknown', status: 'unknown', checks: [], chatgpt_connection: 'unverified', next_steps: [],
  };
  const check = (id, status, reason, nextStep, httpStatus) => {
    report.checks.push({ id, status, reason, ...(Number.isInteger(httpStatus) ? { http_status: httpStatus } : {}) });
    if (status !== 'pass' && nextStep && !report.next_steps.includes(nextStep)) report.next_steps.push(nextStep);
  };
  const errorCheck = (id, error) => check(id, error?.code === 'authentication_failed' ? 'block' : 'unknown',
    error instanceof AuditError ? error.code : 'audit_failed', 'verify_existing_cloudflare_read_access', error?.status);
  const finish = () => {
    report.status = report.checks.some(c => c.status === 'block') ? 'blocked'
      : report.checks.some(c => c.status === 'unknown') ? 'unknown' : 'ready';
    report.next_steps.push('verify_anonymous_discovery_then_authorize_and_refresh_chatgpt_tools');
    return report;
  };
  if (typeof token !== 'string' || !token.trim()) {
    check('api_token', 'block', 'cloudflare_console_token_missing', 'configure_existing_cloudflare_console_token_secret');
    return finish();
  }
  if (!/^[\x21-\x7e]{1,4096}$/.test(token) || typeof fetchImpl !== 'function') {
    check('api_token', 'block', 'invalid_audit_runtime_input', 'verify_existing_cloudflare_console_token_secret'); return finish();
  }
  if (!HEX_ID.test(STUDIO_AUDIT_ACCOUNT_ID)) {
    check('account', 'block', 'repository_account_id_format_invalid', 'verify_repository_account_id_without_guessing'); return finish();
  }
  const api = apiClient(token, fetchImpl, Math.max(1, Math.min(Number(timeoutMs) || 5000, 5000)),
    Math.max(1, Math.min(Number(maxResponseBytes) || 524288, 524288)));
  let settings, worker = PREFERRED_WORKER;
  try { settings = (await api.get(`/workers/scripts/${worker}/settings`)).result; }
  catch (error) {
    if (error.code !== 'not_found') { errorCheck('worker_settings', error); return finish(); }
    try {
      const listed = (await api.get('/workers/scripts')).result;
      if (!Array.isArray(listed)) throw new AuditError('invalid_api_response');
      const matches = listed.slice(0, MAX_WORKERS).filter(w => object(w) && SCRIPT_NAME.test(w.id || '')
        && /^(?:x[-_])?(?:content[-_])?(?:studio|workbench)(?:[-_][a-z0-9]+)*$/.test(w.id));
      report.worker_candidates = matches.slice(0, MAX_CANDIDATES).map(w => w.id);
      if (listed.length > MAX_WORKERS || matches.length !== 1) {
        check('worker_settings', matches.length || listed.length > MAX_WORKERS ? 'unknown' : 'block',
          listed.length > MAX_WORKERS ? 'worker_inventory_limit' : matches.length ? 'multiple_mcp_worker_candidates' : 'mcp_worker_not_found',
          'verify_actual_mcp_worker_name_before_deployment');
        return finish();
      }
      worker = matches[0].id;
      settings = (await api.get(`/workers/scripts/${worker}/settings`)).result;
    } catch (fallbackError) { errorCheck('worker_settings', fallbackError); return finish(); }
  }
  report.worker_name = worker;
  check('worker_settings', 'pass', 'existing_worker_settings_read');
  let extracted;
  try { extracted = extractSettings(settings); }
  catch (error) { check('worker_bindings', 'block', error.code, 'review_existing_mcp_binding_metadata'); return finish(); }
  const { env, hyperdrive } = extracted;
  const resource = safeURL(env.CONTENT_MCP_RESOURCE, 'resource');
  report.resource_url = resource?.href || null;
  report.auth_mode = ['jwt', 'cloudflare_managed_owner_app'].includes(env.CONTENT_MCP_AUTH_MODE) ? env.CONTENT_MCP_AUTH_MODE : 'unknown';
  const managed = report.auth_mode === 'cloudflare_managed_owner_app';
  const issuerValue = managed ? env.CONTENT_MCP_MANAGED_OAUTH_ISSUER : env.CONTENT_MCP_ISSUER;
  report.oauth_issuer = report.auth_mode === 'unknown' ? null
    : safeURL(issuerValue, managed ? 'origin' : 'issuer') ? issuerValue : null;
  for (const [id, key] of [['connector_enabled', 'CONTENT_MCP_ENABLED'], ['workbench_enabled', 'CONTENT_WORKBENCH_ENABLED'],
    ['cache_disabled_declaration', 'HYPERDRIVE_CACHE_DISABLED']]) {
    check(id, env[key] === undefined ? 'unknown' : env[key] === 'true' ? 'pass' : 'block',
      env[key] === undefined ? 'required_plain_text_setting_unavailable' : env[key] === 'true' ? 'enabled' : 'not_enabled',
      'review_existing_mcp_feature_configuration');
  }
  check('resource_url', resource ? 'pass' : env.CONTENT_MCP_RESOURCE === undefined ? 'unknown' : 'block',
    resource ? 'resource_read_from_worker_settings' : 'resource_missing_or_invalid', 'verify_actual_mcp_resource_url');
  if (report.auth_mode === 'unknown') {
    check('auth_configuration', 'unknown', 'auth_mode_not_available_as_known_plain_text', 'verify_actual_mcp_authentication_mode');
  } else {
    try {
      (managed ? studioManagedConfig : studioOAuthConfig)(env);
      check('auth_configuration', 'pass', 'repository_auth_config_validator_passed');
    } catch {
      check('auth_configuration', 'unknown', 'auth_config_invalid_or_required_plain_text_unavailable', 'review_mcp_auth_config_without_exporting_secrets');
    }
  }
  const consoleOrigin = safeURL(env.CONSOLE_ORIGIN, 'origin');
  check('independent_hostname', !resource || !consoleOrigin ? 'unknown' : resource.host === consoleOrigin.host ? 'block' : 'pass',
    !resource || !consoleOrigin ? 'hostname_comparison_unavailable' : resource.host === consoleOrigin.host ? 'mcp_and_console_share_hostname' : 'mcp_hostname_is_separate',
    'verify_mcp_and_console_have_separate_hostnames');

  const jobs = [
    (async () => {
      try {
        const exposure = (await api.get(`/workers/scripts/${worker}/subdomain`)).result;
        check('preview_urls', exposure?.previews_enabled === false ? 'pass' : exposure?.previews_enabled === true ? 'block' : 'unknown',
          exposure?.previews_enabled === false ? 'preview_urls_disabled' : 'preview_urls_not_verified_disabled', 'verify_mcp_worker_preview_urls_are_disabled');
        if (!resource) return;
        if (!resource.hostname.endsWith('.workers.dev')) {
          check('resource_route', 'unknown', 'custom_domain_route_not_inspected', 'verify_existing_custom_domain_maps_to_mcp_worker'); return;
        }
        const accountSubdomain = (await api.get('/workers/subdomain')).result?.subdomain;
        if (typeof accountSubdomain !== 'string' || !SCRIPT_NAME.test(accountSubdomain)) throw new AuditError('invalid_api_response');
        const matches = resource.hostname === `${worker}.${accountSubdomain}.workers.dev`;
        check('resource_route', matches && exposure?.enabled === true ? 'pass' : 'block',
          matches && exposure?.enabled === true ? 'workers_dev_route_verified' : 'workers_dev_route_mismatch_or_disabled',
          'verify_actual_worker_route_and_resource_setting');
      } catch (error) { errorCheck('worker_exposure', error); }
    })(),
    (async () => {
      if (!hyperdrive) { check('hyperdrive', 'block', 'hyperdrive_binding_missing', 'verify_existing_mcp_hyperdrive_binding'); return; }
      try {
        const configuration = (await api.get(`/hyperdrive/configs/${hyperdrive}`)).result;
        // Deliberately never access the origin object (including user/password/connection details).
        if (configuration?.id !== hyperdrive) throw new AuditError('hyperdrive_identity_mismatch');
        check('hyperdrive_cache', configuration?.caching?.disabled === true ? 'pass' : configuration?.caching?.disabled === false ? 'block' : 'unknown',
          configuration?.caching?.disabled === true ? 'cache_disabled_read_back' : 'cache_not_verified_disabled', 'verify_existing_hyperdrive_cache_configuration');
        const consoleSettings = extractSettings((await api.get(`/workers/scripts/${CONSOLE_WORKER}/settings`)).result);
        check('independent_hyperdrive', !consoleSettings.hyperdrive ? 'unknown' : consoleSettings.hyperdrive === hyperdrive ? 'block' : 'pass',
          !consoleSettings.hyperdrive ? 'console_hyperdrive_not_identified' : consoleSettings.hyperdrive === hyperdrive ? 'mcp_reuses_console_hyperdrive' : 'dedicated_hyperdrive_binding_verified',
          'verify_mcp_uses_its_existing_dedicated_database_connection');
      } catch (error) { errorCheck('hyperdrive_inspection', error); }
    })(),
  ];
  if (managed) jobs.push((async () => {
    const aud = env.CONTENT_MCP_ACCESS_AUD, originalAud = env.CONTENT_MCP_ORIGINAL_CONSOLE_AUD;
    if (!AUDIENCE.test(aud || '') || !AUDIENCE.test(originalAud || '')) {
      check('access_application', 'unknown', 'access_audience_unavailable', 'verify_mcp_access_audience_bindings'); return;
    }
    if (aud === originalAud) { check('access_application', 'block', 'mcp_reuses_console_audience', 'verify_separate_mcp_access_application'); return; }
    try {
      const matches = (await api.list('/access/apps', { aud })).filter(app => app?.aud === aud);
      if (matches.length !== 1 || !APP_ID.test(matches[0]?.id || '')) {
        check('access_application', matches.length ? 'unknown' : 'block', matches.length ? 'access_application_ambiguous' : 'access_application_not_found', 'verify_mcp_access_application'); return;
      }
      const app = (await api.get(`/access/apps/${matches[0].id}`)).result;
      if (!object(app) || app.aud !== aud || app.id !== matches[0].id) throw new AuditError('access_application_identity_mismatch');
      check('access_application', ['self_hosted', 'mcp', 'mcp_portal'].includes(app.type) ? 'pass' : 'block',
        ['self_hosted', 'mcp', 'mcp_portal'].includes(app.type) ? 'dedicated_access_audience_verified' : 'unsupported_access_application_type',
        'verify_mcp_access_application_type');
      if (resource && consoleOrigin) check('access_hostname', ...appHostStatus(app, resource.hostname, consoleOrigin.hostname), 'verify_mcp_access_application_destinations');
      else check('access_hostname', 'unknown', 'resource_or_console_hostname_unavailable', 'verify_actual_mcp_resource_url');
      const consoleApps = (await api.list('/access/apps', { aud: originalAud })).filter(candidate => candidate?.aud === originalAud);
      if (consoleApps.length === 1 && consoleOrigin && resource) {
        const [state] = appHostStatus(consoleApps[0], consoleOrigin.hostname, resource.hostname);
        check('console_access_reference', state, state === 'pass' ? 'original_console_audience_and_hostname_verified' : 'console_access_reference_requires_review',
          'verify_original_console_access_audience_without_changing_it');
      } else check('console_access_reference', 'unknown', 'original_console_access_reference_unverified',
        'verify_original_console_access_audience_without_changing_it');
      const oauth = app.oauth_configuration;
      check('managed_oauth', oauth?.enabled === true ? 'pass' : oauth?.enabled === false ? 'block' : 'unknown',
        oauth?.enabled === true ? 'managed_oauth_enabled_read_back' : 'managed_oauth_not_verified_enabled', 'verify_managed_oauth_on_existing_mcp_access_application');
      // A successful initial connection is not evidence that the approved refresh grant is configured.
      if (env.CONTENT_MCP_LONG_GRANT_APPROVED === 'true' && ['86400','604800','1209600','2592000'].includes(env.CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS)) {
        const seconds = durationSeconds(oauth?.grant?.session_duration);
        const matches = seconds === Number(env.CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS);
        check('approved_refresh_grant', matches ? 'pass' : 'unknown',
          matches ? 'provider_grant_matches_approved_lifetime' : 'provider_grant_not_verified_at_approved_lifetime',
          'read_back_exact_refresh_grant_without_changing_browser_sessions');
      }
      const dcr = oauth?.dynamic_client_registration;
      if (dcr?.allow_any_on_localhost === true || dcr?.allow_any_on_loopback === true) {
        check('oauth_client_registration', 'block', 'loopback_client_registration_allowed', 'review_mcp_oauth_registration_restrictions');
      } else if (dcr?.enabled !== true || dcr?.allow_any_on_localhost !== false || dcr?.allow_any_on_loopback !== false
          || !Array.isArray(dcr?.allowed_uris) || !dcr.allowed_uris.length) {
        check('oauth_client_registration', 'unknown', 'oauth_registration_or_exact_callback_not_verified', 'verify_actual_chatgpt_callback_registration');
      } else {
        const exactHTTPS = dcr.allowed_uris.every(uri => typeof uri === 'string' && !uri.includes('*') && safeURL(uri, 'issuer'));
        check('oauth_client_registration', exactHTTPS ? 'pass' : 'block', exactHTTPS ? 'registration_restricted_to_exact_https_callbacks' : 'unsafe_or_wildcard_oauth_callback',
          'verify_actual_chatgpt_callback_registration');
      }
      for (const [id, value] of [['oauth_access_token_lifetime', oauth?.grant?.access_token_lifetime], ['access_session_lifetime', app.session_duration]]) {
        const seconds = durationSeconds(value);
        check(id, seconds === null ? 'unknown' : seconds <= 3600 ? 'pass' : 'block',
          seconds === null ? 'lifetime_not_returned_or_not_understood' : seconds <= 3600 ? 'configured_lifetime_within_verifier_limit' : 'configured_lifetime_exceeds_verifier_limit',
          'verify_access_assertion_and_token_lifetimes_against_worker_one_hour_limit');
      }
      const policies = await api.list(`/access/apps/${app.id}/policies`);
      if (typeof env.CONTENT_MCP_OWNER_EMAIL !== 'string' || !env.CONTENT_MCP_OWNER_EMAIL.includes('@')) {
        check('owner_policy', 'unknown', 'owner_email_unavailable_for_private_comparison', 'verify_owner_policy_without_exporting_identity');
      } else check('owner_policy', ...ownerPolicyStatus(policies, env.CONTENT_MCP_OWNER_EMAIL.toLowerCase()), 'verify_existing_owner_only_access_policy');
      const policyDurations = policies.filter(p => p?.decision === 'allow' && p.session_duration !== undefined).map(p => durationSeconds(p.session_duration));
      if (policyDurations.some(value => value === null || value > 3600)) {
        check('policy_session_lifetime', policyDurations.includes(null) ? 'unknown' : 'block', 'policy_session_override_requires_review',
          'verify_access_assertion_and_token_lifetimes_against_worker_one_hour_limit');
      }
    } catch (error) { errorCheck('access_inspection', error); }
  })());
  else check('oauth_provider', 'unknown', 'external_oauth_runtime_not_verified_by_cloudflare_audit', 'verify_existing_oauth_metadata_and_client_registration');
  await Promise.all(jobs);
  report.checks.sort((a, b) => a.id.localeCompare(b.id));
  report.next_steps.sort();
  return finish();
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const report = await inspectStudioConnection({ token: process.env.CLOUDFLARE_CONSOLE_TOKEN });
    process.stdout.write(JSON.stringify(report, null, 2) + '\n');
    process.exitCode = report.status === 'ready' ? 0 : 1;
  } catch {
    process.stdout.write(JSON.stringify({ schema_version: 1, read_only: true, account_id: STUDIO_AUDIT_ACCOUNT_ID,
      worker_name: null, worker_candidates: [], resource_url: null, oauth_issuer: null, auth_mode: 'unknown', status: 'blocked',
      checks: [{ id: 'audit_runtime', status: 'block', reason: 'unexpected_audit_failure' }],
      chatgpt_connection: 'unverified', next_steps: ['review_audit_runtime_without_printing_credentials'] }) + '\n');
    process.exitCode = 1;
  }
}
