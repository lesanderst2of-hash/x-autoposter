// Deliberately cannot accept a Request, headers, payload, error, identity or URL.
export const DIAGNOSTIC_STAGES = Object.freeze(['ingress', 'target', 'auth', 'protocol', 'body', 'initialize', 'tools_list', 'tools_call']);
export const DIAGNOSTIC_STATUSES = Object.freeze(['ok', 'accepted', 'http_400', 'http_401', 'http_403', 'http_404', 'http_405', 'http_406', 'http_413', 'http_415', 'http_503', 'auth_missing_assertion', 'auth_format_rejected', 'auth_identity_rejected', 'auth_time_rejected', 'auth_exp_invalid', 'auth_expired', 'auth_iat_invalid', 'auth_iat_future', 'auth_interval_rejected', 'auth_lifetime_rejected', 'auth_nbf_invalid', 'auth_nbf_future', 'auth_jwks_unavailable', 'auth_signature_rejected', 'unsupported_protocol', 'invalid_accept', 'invalid_content_type', 'invalid_body', 'invalid_rpc', 'invalid_parameters', 'unknown_method', 'service_error']);
export const DIAGNOSTIC_METHODS = Object.freeze(['post', 'get', 'delete', 'other']);
export const DIAGNOSTIC_PROTOCOLS = Object.freeze(['none', '2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05', '2024-10-07', 'other']);
export const DIAGNOSTIC_LIMIT = 64;
const KEYS = Object.freeze(['stage', 'status', 'method', 'protocol']);
const options = { stage: DIAGNOSTIC_STAGES, status: DIAGNOSTIC_STATUSES, method: DIAGNOSTIC_METHODS, protocol: DIAGNOSTIC_PROTOCOLS };
export function validateDiagnosticEvent(value) {
  if (!value || Object.getPrototypeOf(value) !== Object.prototype || Reflect.ownKeys(value).length !== KEYS.length) return null;
  const result = {};
  for (const key of KEYS) {
    const descriptor = Object.getOwnPropertyDescriptor(value, key);
    if (!descriptor || !Object.hasOwn(descriptor, 'value') || typeof descriptor.value !== 'string' || !options[key].includes(descriptor.value)) return null;
    result[key] = descriptor.value;
  }
  return Object.freeze(result);
}
export function diagnosticWindow(env) {
  const start = env?.DIAGNOSTIC_START_UTC, end = env?.DIAGNOSTIC_END_UTC;
  const format = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/;
  if (typeof start !== 'string' || typeof end !== 'string' || !format.test(start) || !format.test(end)) return null;
  const startMs = Date.parse(start), endMs = Date.parse(end);
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || new Date(startMs).toISOString() !== start.replace('Z', '.000Z') || new Date(endMs).toISOString() !== end.replace('Z', '.000Z') || endMs <= startMs || endMs - startMs > 30 * 60 * 1000) return null;
  return Object.freeze({ start, end, startMs, endMs });
}
export function eventKey(event) { return KEYS.map(key => event[key]).join('|'); }
export function emptySummary(state = 'inactive') { return { state, accepted: 0, limit: DIAGNOSTIC_LIMIT, counters: [] }; }
export function decodeCounter(key, count) {
  if (!Number.isSafeInteger(count) || count < 1 || count > DIAGNOSTIC_LIMIT || typeof key !== 'string') return null;
  const parts = key.split('|');
  if (parts.length !== 4) return null;
  const event = validateDiagnosticEvent(Object.fromEntries(KEYS.map((name, index) => [name, parts[index]])));
  return event ? { ...event, count } : null;
}
