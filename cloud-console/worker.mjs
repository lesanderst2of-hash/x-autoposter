/* Private operational console. No AI, X or Buffer API clients live here. */
import { sanitizeAgentTrends, displayConfig } from "./trends-agent.mjs";
import { dailySchedule } from "./schedule.mjs";
import { deploymentStatus } from "./deployment-status.mjs";
import { postPresentation, projectSupplyStats, generationStats } from "./post-presentation.mjs";
const encoder = new TextEncoder();
const SOURCE = "X official recent-search sampled posts";
const SCOPE_NOTICE = "观察池内热度，不代表 X 全站或华语圈官方热榜。";
const EVIDENCE_NOTICE = "原帖仅证明作者发言；互动计数不证明帖文中的事实。";
const POST_STATES = ["ready", "queued", "published", "sending", "uncertain", "rejected", "expired", "failed", "cancelled"];
const METRICS = ["likes", "reposts", "replies", "quotes", "views"];
const CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'";

class HttpError extends Error {
  constructor(status, message, code = null) { super(message); this.status = status; this.code = code; }
}
function protect(response) {
  const headers = new Headers(response.headers);
  headers.set("Cache-Control", "no-store, private, max-age=0");
  headers.set("Pragma", "no-cache");
  headers.set("Content-Security-Policy", CSP);
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "no-referrer");
  headers.set("Permissions-Policy", "camera=(), microphone=(), geolocation=()");
  headers.set("Strict-Transport-Security", "max-age=31536000");
  headers.delete("Access-Control-Allow-Origin");
  return new Response(response.body, { status: response.status, headers });
}
function json(value, status = 200) {
  return protect(Response.json(value, { status }));
}
function config(env) {
  try {
    const team = new URL(env.TEAM_DOMAIN), origin = new URL(env.CONSOLE_ORIGIN);
    if (team.protocol !== "https:" || team.origin !== env.TEAM_DOMAIN || !/^[a-z0-9-]+\.cloudflareaccess\.com$/.test(team.hostname)
        || origin.protocol !== "https:" || origin.origin !== env.CONSOLE_ORIGIN || origin.username || origin.password || origin.port
        || typeof env.OWNER_EMAIL !== "string" || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(env.OWNER_EMAIL)
        || typeof env.POLICY_AUD !== "string" || !/^[A-Za-z0-9_-]{16,256}$/.test(env.POLICY_AUD)
        || env.HYPERDRIVE_CACHE_DISABLED !== "true" || typeof env.HYPERDRIVE?.connectionString !== "string"
        || !/^postgres(?:ql)?:\/\//.test(env.HYPERDRIVE.connectionString)) throw new Error();
    return { team: team.origin, origin: origin.origin, owner: env.OWNER_EMAIL.toLowerCase(), aud: env.POLICY_AUD };
  } catch { throw new HttpError(503, "控制台服务尚未完成配置"); }
}
function decodePart(part) {
  if (!/^[A-Za-z0-9_-]+$/.test(part)) throw new Error();
  const raw = atob(part.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, c => c.charCodeAt(0));
}
function decodeJSON(part) {
  const value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(decodePart(part)));
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error();
  return value;
}
async function digest(value) {
  const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(value)));
  return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}
function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let different = 0;
  for (let i = 0; i < a.length; i++) different |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return different === 0;
}
async function limitedBody(request, maximum) {
  if (!request.body) return "";
  const reader = request.body.getReader(), chunks = []; let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read(); if (done) break;
      size += value.byteLength;
      if (size > maximum) { await reader.cancel(); throw new HttpError(400, "请求过大"); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(size); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  try { return new TextDecoder("utf-8", { fatal: true }).decode(bytes); }
  catch { throw new HttpError(400, "请求格式错误"); }
}
const ACCESS_FAILURE_STAGES = new Set(["token_parse", "header", "claims", "jwks_fetch", "jwks_parse", "key", "signature"]);
function reportAccessFailure(stage) {
  if (ACCESS_FAILURE_STAGES.has(stage)) console.warn("console_access_verification_failed=" + stage);
}
export function accessVerifier(fetcher = fetch, clock = Date.now, report = reportAccessFailure) {
  const cache = new Map();
  return async (request, settings) => {
    const token = request.headers.get("Cf-Access-Jwt-Assertion");
    if (!token) throw new HttpError(401, "请先通过 Cloudflare Access 登录");
    let stage = "token_parse";
    try {
      if (token.length > 16000) throw new Error();
      const parts = token.split(".");
      if (parts.length !== 3) throw new Error();
      const header = decodeJSON(parts[0]), claims = decodeJSON(parts[1]), now = Math.floor(clock() / 1000);
      stage = "header";
      if (header.alg !== "RS256" || typeof header.kid !== "string" || !/^[A-Za-z0-9_-]{1,256}$/.test(header.kid)
          || ["crit", "jku", "jwk", "x5u"].some(k => Object.hasOwn(header, k))) throw new Error();
      stage = "claims";
      if (claims.iss !== settings.team || claims.type !== "app" || typeof claims.email !== "string"
          || claims.email.toLowerCase() !== settings.owner || !Number.isSafeInteger(claims.exp) || claims.exp <= now
          || !Number.isSafeInteger(claims.iat) || claims.iat > now || claims.iat >= claims.exp
          || Object.hasOwn(claims, "nbf") && (!Number.isSafeInteger(claims.nbf) || claims.nbf > now)
          || !(claims.aud === settings.aud || Array.isArray(claims.aud) && claims.aud.length === 1 && claims.aud[0] === settings.aud)) throw new Error();
      let current = cache.get(settings.team);
      if (!current || current.until <= clock()) {
        stage = "jwks_fetch";
        const response = await fetcher(settings.team + "/cdn-cgi/access/certs", {
          // Workerd rejects redirect:"error". Manual keeps the request on the
          // configured public-key endpoint; every 3xx response is denied below.
          redirect: "manual", signal: AbortSignal.timeout(5000), headers: { Accept: "application/json" },
        });
        if (response.status >= 300 && response.status < 400 || !response.ok
            || !response.headers.get("content-type")?.includes("application/json")) throw new Error();
        const body = await response.text();
        stage = "jwks_parse";
        if (encoder.encode(body).length > 128000) throw new Error();
        const jwks = JSON.parse(body);
        if (!Array.isArray(jwks.keys) || jwks.keys.length < 1 || jwks.keys.length > 10) throw new Error();
        current = { keys: jwks.keys, until: clock() + 300000 }; cache.set(settings.team, current);
      }
      stage = "key";
      const matches = current.keys.filter(k => k.kid === header.kid && k.kty === "RSA" && (!k.alg || k.alg === "RS256")
        && (!k.use || k.use === "sig") && typeof k.n === "string" && k.n.length >= 342 && k.n.length <= 1400
        && typeof k.e === "string" && /^[A-Za-z0-9_-]{1,16}$/.test(k.e) && !Object.hasOwn(k, "d"));
      if (matches.length !== 1) throw new Error();
      const key = await crypto.subtle.importKey("jwk", matches[0], { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
      stage = "signature";
      if (!await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, decodePart(parts[2]), encoder.encode(parts[0] + "." + parts[1]))) throw new Error();
      return { identity: { email: settings.owner }, csrf_token: await digest("console-csrf-v1:" + token) };
    } catch {
      // Only a fixed stage reaches diagnostics. JWTs, claims, headers, keys and
      // exception strings remain private; a reporter failure cannot grant access.
      if (typeof report === "function" && ACCESS_FAILURE_STAGES.has(stage)) {
        try { report(stage); } catch { /* Authentication remains denied. */ }
      }
      throw new HttpError(403, "登录凭据无效或没有访问权限");
    }
  };
}
async function connectDatabase(env) {
  const { default: postgres } = await import("postgres");
  return postgres(env.HYPERDRIVE.connectionString, { max: 1, fetch_types: false, prepare: true, connect_timeout: 5, idle_timeout: 5 });
}
const DATABASE_FAILURE_STAGES = new Set(["connect", "begin", "settings", "read", "write", "end"]);
const DATABASE_FAILURE_CODES = new Set([
  "CONNECT_TIMEOUT", "CONNECTION_CLOSED", "CONNECTION_DESTROYED", "CONNECTION_ENDED",
  "ECONNRESET", "ECONNREFUSED", "ETIMEDOUT", "EPIPE", "ENOTFOUND", "EAI_AGAIN",
  "08000", "08001", "08003", "08004", "08006", "08007", "08P01",
  "28000", "28P01", "3D000", "3F000", "40001", "40P01", "53300",
  "57014", "57P01", "57P02", "57P03", "58000", "55P03",
  "42501", "42P01", "42883", "42601", "42804", "26000", "25P02", "25006",
]);
function reportDatabaseFailure(stage, code) {
  if (DATABASE_FAILURE_STAGES.has(stage) && (code === "unknown" || DATABASE_FAILURE_CODES.has(code))) {
    console.warn("console_database_failed=" + stage + ":" + code);
  }
}
function databaseFailure(stage, error, report) {
  if (error instanceof HttpError || !DATABASE_FAILURE_STAGES.has(stage)) return null;
  let code = "unknown";
  try {
    const candidate = error?.code;
    if (typeof candidate === "string" && DATABASE_FAILURE_CODES.has(candidate)) code = candidate;
  }
  catch { /* Even a throwing code getter cannot change the original failure. */ }
  // Never pass the exception, message, SQL, parameters or connection details.
  if (typeof report === "function") {
    try { Promise.resolve(report(stage, code)).catch(() => {}); }
    catch { /* Diagnostics cannot affect the response. */ }
  }
  return code;
}
async function transaction(env, connect, operation, write = false, report = reportDatabaseFailure) {
  for (let attempt = 0; attempt < 2; attempt++) {
    let sql, stage = "connect";
    try {
      sql = await connect(env);
      stage = "begin";
      return await sql.begin(write ? "read write" : "read only", async tx => {
        stage = "settings";
        await tx`SET LOCAL search_path TO xautoposter`;
        await tx`SET LOCAL statement_timeout TO '5000ms'`;
        await tx`SET LOCAL lock_timeout TO '1000ms'`;
        stage = write ? "write" : "read";
        return operation(tx);
      });
    } catch (error) {
      const code = databaseFailure(stage, error, report);
      // Rebuild once only for an observed transient closure before read work.
      // Write transactions and failures after BEGIN are never retried.
      if (!write && attempt === 0 && ["connect", "begin"].includes(stage) && code === "CONNECTION_CLOSED") continue;
      throw error;
    } finally {
      if (sql) {
        try { await sql.end({ timeout: 2 }); }
        // A resolved begin() already confirmed COMMIT. Cleanup cannot undo that
        // result or obscure the original transaction failure, and never retries.
        catch (error) { databaseFailure("end", error, report); }
      }
    }
  }
}
function clean(value, max = 1000) {
  if (typeof value !== "string") return null;
  const result = value.replace(/(?:sk-[A-Za-z0-9_-]{12,}|Bearer\s+\S+|postgres(?:ql)?:\/\/\S+|(?:api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*\S+)/gi, "[已隐藏]");
  return max === null ? result : result.slice(0, max);
}
function mediaUrl(raw) {
  if (typeof raw !== "string" || raw.length > 4096 || /[\x00-\x20\x7f\\]/.test(raw) || clean(raw, null) !== raw) return null;
  try {
    const url = new URL(raw), host = url.hostname.toLowerCase();
    if (url.protocol !== "https:" || url.username || url.password || url.port && url.port !== "443"
        || !host.includes(".") || host.endsWith(".localhost") || host.endsWith(".local")
        || /^(?:0|10|127)\./.test(host) || /^(?:192\.168|169\.254)\./.test(host)
        || /^172\.(?:1[6-9]|2\d|3[01])\./.test(host)) return null;
    for (const key of url.searchParams.keys()) {
      if (/^(?:api[_-]?key|key|access[_-]?token|token|password|secret|signature|x-amz-.+|x-goog-.+)$/i.test(key)) return null;
    }
    return url.href;
  } catch { return null; }
}
function postMedia(raw, body, status) {
  // Read only selected source attachments; do not return the private evidence record.
  if (typeof raw !== "string" || raw.length > 6000000) return {};
  let evidence; try { evidence = JSON.parse(raw); } catch { return {}; }
  if (!evidence || typeof evidence !== "object" || Array.isArray(evidence)) return {};
  const sourceLines = new Set(typeof body === "string" ? body.split(/\r?\n/).map(line => line.trim()) : []);
  const cited = new Set((Array.isArray(evidence.claims) ? evidence.claims.slice(0, 256) : [])
    .filter(claim => claim && typeof claim.source_id === "string").map(claim => claim.source_id));
  const sources = new Set((Array.isArray(evidence.news) ? evidence.news.slice(0, 256) : [])
    .filter(source => source && cited.has(source.id) && sourceLines.has(source.url)).map(source => mediaUrl(source.url)).filter(Boolean));
  const media = [], seen = new Set();
  for (const item of (Array.isArray(evidence.media) ? evidence.media.slice(0, 16) : [])) {
    if (!item || !["image", "video", "gif"].includes(item.type)) continue;
    const url = mediaUrl(item.url), source_url = mediaUrl(item.source_url);
    if (!url || !source_url || !sources.has(source_url) || seen.has(url)) continue;
    seen.add(url); media.push({ type: item.type, url, source_url });
    if (media.length === 4) break;
  }
  const result = media.length ? { media } : {};
  const delivery = evidence.media_delivery;
  if (delivery && ["attached", "text_fallback"].includes(delivery.status)) {
    result.media_delivery = { status: delivery.status };
    if (delivery.status === "text_fallback" && delivery.reason === "media_rejected") result.media_delivery.reason = "media_rejected";
  }
  result.presentation = postPresentation(evidence, body, media, status, mediaUrl, clean);
  if (result.presentation.intent === "native_quote" || result.presentation.delivery === "not_submitted") delete result.media_delivery;
  return result;
}
function stamp(value) {
  if (typeof value !== "string") return null;
  if (value.includes(" ")) {
    // Old TEXT rows may contain PostgreSQL's UTC display form. Normalize only
    // that known format so browsers receive an ISO timestamp with milliseconds.
    const legacy = /^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?\+00$/.exec(value);
    if (!legacy) return null;
    const prefix = legacy[1] + "T" + legacy[2], milliseconds = (legacy[3] || "").padEnd(3, "0").slice(0, 3);
    const instant = Date.parse(prefix + "." + milliseconds + "Z");
    if (!Number.isFinite(instant)) return null;
    const normalized = new Date(instant).toISOString();
    // Date.parse can roll an impossible calendar date into the next month.
    return normalized.slice(0, 19) === prefix ? normalized : null;
  }
  return Number.isFinite(Date.parse(value)) ? value : null;
}
function iso(date) { return date.toISOString().replace(/\.\d{3}Z$/, "+00:00"); }
function numeric(value) { const n = Number(value); return value !== null && Number.isFinite(n) && n >= 0 ? n : null; }
function metricValues(value) {
  return value && typeof value === "object" && !Array.isArray(value) && METRICS.every(k =>
    value[k] === null || Number.isSafeInteger(value[k]) && value[k] >= 0);
}
function closeNumber(a, b, tolerance = 0.000001) { return typeof a === "number" && Number.isFinite(a) && Math.abs(a - b) <= tolerance; }
function control(row) {
  if (!row || ![0, 1].includes(row.paused)) throw new HttpError(503, "数据库控制状态不可用");
  return { paused: row.paused === 1, reason: clean(row.reason), updated_at: stamp(row.updated_at) };
}
function stats(value) {
  let source; try { source = JSON.parse(value); } catch { return {}; }
  const result = {};
  for (const key of ["collected", "selected_topics", "submitted", "fresh_candidates", "queue_size", "available_slots", "generated",
    "editorial_source_rejections", "x_trend_candidates", "selected", "published", "queued", "rejected", "expired"]) {
    if (Number.isSafeInteger(source?.[key]) && source[key] >= 0 && source[key] <= 1000000) result[key] = source[key];
  }
  for (const key of ["sample_count", "requests_attempted", "requests_completed"]) {
    const value = source?.x_trends?.[key];
    if (Number.isSafeInteger(value) && value >= 0 && value <= 1000000) result["x_" + key] = value;
  }
  const supply = projectSupplyStats(source?.project_supply);
  if (supply) result.project_supply = supply;
  Object.assign(result, generationStats(source) || {});
  return result;
}
function runs(rows) {
  return rows.map(r => ({ id: clean(r.id, 128), status: clean(r.status, 100), started_at: stamp(r.started_at), finished_at: stamp(r.finished_at), stats: stats(r.stats_json) }));
}
async function usage(tx, since) {
  const rows = await tx`SELECT COUNT(*)::integer AS calls, COALESCE(SUM(effective_usd),0) AS effective_usd,
    COALESCE(SUM(input_tokens),0) AS input_tokens, COALESCE(SUM(output_tokens),0) AS output_tokens,
    COUNT(*) FILTER (WHERE result='reserved')::integer AS unconfirmed FROM api_usage WHERE provider='openai' AND created_at>=${since}`;
  return { effective_usd: numeric(rows[0]?.effective_usd), calls: numeric(rows[0]?.calls), input_tokens: numeric(rows[0]?.input_tokens), output_tokens: numeric(rows[0]?.output_tokens), unconfirmed: numeric(rows[0]?.unconfirmed) };
}
export function sanitizeTrends(report, now, expected = {}) {
  const empty = status => ({ status, scope: clean(expected.scope || "币圈、华人博主、互联网趣事", 200), observed_at: null, records: [], scope_notice: SCOPE_NOTICE, evidence_notice: EVIDENCE_NOTICE });
  if (expected.enabled !== true) return empty("disabled");
  if (!report) return empty("not_sampled");
  if (report.version !== 1 || report.status !== "sampled" || report.source !== SOURCE || !stamp(report.observed_at)
      || report.checked_at !== report.observed_at || report.scope !== expected.scope
      || report.config_fingerprint !== expected.config_fingerprint || report.scope_hash !== expected.scope_hash
      || !Array.isArray(report.records) || report.records.length > 200 || report.sample_count !== report.records.length
      || Date.parse(report.observed_at) > now || !Number.isFinite(expected.max_snapshot_age_hours)
      || expected.max_snapshot_age_hours <= 0 || expected.max_snapshot_age_hours > 24) return empty("invalid_snapshot");
  if (Date.parse(report.observed_at) < now - expected.max_snapshot_age_hours * 3600000) return { ...empty("expired"), observed_at: report.observed_at };
  const records = [];
  for (const row of report.records) {
    if (!row || typeof row.id !== "string" || !/^\d{1,25}$/.test(row.id) || typeof row.author_id !== "string" || !/^\d{1,25}$/.test(row.author_id)
        || typeof row.text !== "string" || row.text.length < 1 || row.text.length > 25000
        || !stamp(row.created_at) || row.observed_at !== report.observed_at || Date.parse(row.created_at) > Date.parse(row.observed_at)
        || !metricValues(row.metrics) || !["api_expansion", "author_id_only", "previous_sample_metadata"].includes(row.identity_source)) return empty("invalid_snapshot");
    const handle = row.author_handle;
    if (handle !== null && (typeof handle !== "string" || !/^[A-Za-z0-9_]{1,15}$/.test(handle))) return empty("invalid_snapshot");
    const url = row.identity_source === "api_expansion" && handle ? "https://x.com/" + handle + "/status/" + row.id : "https://x.com/i/web/status/" + row.id;
    if (row.url !== url || typeof row.context_complete !== "boolean" || typeof row.score !== "number" || numeric(row.score) === null || row.score > 100
        || !Array.isArray(row.observations) || row.observations.length < 1 || row.observations.length > 2) return empty("invalid_snapshot");
    if (row.observations.some(o => !o || !stamp(o.observed_at) || Date.parse(o.observed_at) < Date.parse(row.created_at)
        || Date.parse(o.observed_at) > Date.parse(row.observed_at) || !metricValues(o.metrics))) return empty("invalid_snapshot");
    const latest = row.observations.at(-1);
    if (latest.observed_at !== row.observed_at || METRICS.some(k => latest.metrics[k] !== row.metrics[k])) return empty("invalid_snapshot");
    let velocity = null;
    if (row.observations.length === 2) {
      const first = row.observations[0], elapsed = (Date.parse(row.observed_at) - Date.parse(first.observed_at)) / 1000;
      if (elapsed < (expected.minimum_sample_minutes || 10) * 60 || elapsed > 86400
          || METRICS.some(k => first.metrics[k] === null || row.metrics[k] === null || row.metrics[k] < first.metrics[k]) || !row.growth) return empty("invalid_snapshot");
      const deltas = Object.fromEntries(METRICS.map(k => [k, row.metrics[k] - first.metrics[k]]));
      const delta = METRICS.slice(0, 4).reduce((n, k) => n + deltas[k], 0);
      velocity = Math.round(delta * 3600 / elapsed * 1000000) / 1000000;
      if (row.growth.from_observed_at !== first.observed_at || row.growth.to_observed_at !== row.observed_at
          || !row.growth.deltas || METRICS.some(k => row.growth.deltas[k] !== deltas[k]) || row.growth.interactions_delta !== delta
          || !closeNumber(row.growth.interval_minutes, elapsed / 60) || !closeNumber(row.growth.interactions_per_hour, velocity)) return empty("invalid_snapshot");
    } else if (row.growth !== null) return empty("invalid_snapshot");
    if (velocity === null ? row.velocity_per_hour !== null : !closeNumber(row.velocity_per_hour, velocity)) return empty("invalid_snapshot");
    const total = METRICS.slice(0, 4).some(k => row.metrics[k] === null) ? null : METRICS.slice(0, 4).reduce((n, k) => n + row.metrics[k], 0);
    if (row.total_interactions !== total) return empty("invalid_snapshot");
    const lookback = expected.lookback_hours || 18, age = (Date.parse(row.observed_at) - Date.parse(row.created_at)) / 3600000;
    if (!Number.isFinite(lookback) || lookback <= 0 || lookback > 168 || age > lookback) return empty("invalid_snapshot");
    const score = Math.round(100 * (0.65 * (1 - Math.exp(-(total || 0) / 100)) + 0.2 * (1 - Math.exp(-(velocity || 0) / 100)) + 0.15 * Math.max(0, 1 - age / lookback)) * 100) / 100;
    if (!closeNumber(row.score, score)) return empty("invalid_snapshot");
    records.push({ id: row.id, url, text: clean(row.text, 25000), author_id: row.author_id, author_handle: handle,
      author_name: clean(row.author_name, 100), created_at: row.created_at, observed_at: row.observed_at,
      metrics: Object.fromEntries(METRICS.map(k => [k, row.metrics[k]])), total_interactions: total,
      velocity_per_hour: row.velocity_per_hour ?? null, score: row.score, context_complete: row.context_complete });
  }
  return { ...empty("sampled"), observed_at: report.observed_at, records };
}
function trackingConfig(env) {
  try {
    const value = JSON.parse(env.TRACKING_DISPLAY_JSON || "{}");
    if (value.backend === "agent_reach") return displayConfig(value);
    if (value.enabled === true && (!/^[a-f0-9]{64}$/.test(value.config_fingerprint) || !/^[a-f0-9]{64}$/.test(value.scope_hash)
        || typeof value.scope !== "string" || !Number.isFinite(value.max_snapshot_age_hours) || value.max_snapshot_age_hours <= 0 || value.max_snapshot_age_hours > 24)) throw new Error();
    return value;
  } catch { return { enabled: false }; }
}
async function defaultSchedule(env, now) {
  try {
    if (typeof env.SCHEDULE_JSON !== "string") return null;
    return await dailySchedule(JSON.parse(env.SCHEDULE_JSON), now);
  } catch { return null; }
}
export function createWorker({ fetcher = fetch, clock = Date.now, connect = connectDatabase, schedule = defaultSchedule, report = reportAccessFailure,
  reportDatabase = reportDatabaseFailure } = {}) {
  const verify = accessVerifier(fetcher, clock, report);
  return { async fetch(request, env) {
    const url = new URL(request.url);
    const database = (operation, write = false) => transaction(env, connect, operation, write, reportDatabase);
    try {
      if (request.method === "GET" && (url.pathname === "/login.html" || url.pathname === "/login.css"
          || url.pathname === "/" && !request.headers.has("Cf-Access-Jwt-Assertion"))) {
        if (!env.ASSETS?.fetch) throw new HttpError(503, "登录页面尚未部署");
        const asset = new Request(new URL(url.pathname === "/" ? "/login.html" : url.pathname, url.origin), request);
        return protect(await env.ASSETS.fetch(asset));
      }
      const settings = config(env);
      if (url.origin !== settings.origin) throw new HttpError(403, "访问地址不匹配");
      const session = await verify(request, settings);
      if (request.method === "GET" && url.pathname === "/api/session") return json({ authenticated: true, ...session });
      if (request.method === "GET" && url.pathname === "/api/deployment") {
        if (url.search) throw new HttpError(400, "不支持的查询参数");
        return json(await database(async tx => {
          const rows = await tx`SELECT created_at,message FROM events WHERE event_type='deployment_status' ORDER BY created_at DESC LIMIT 1`;
          return { deployment: deploymentStatus(rows[0], clock()) };
        }));
      }
      if (request.method === "GET" && url.pathname === "/api/overview") {
        if (url.search) throw new HttpError(400, "不支持的查询参数");
        const now = new Date(clock()), day = new Date(now); day.setUTCHours(0, 0, 0, 0);
        const month = new Date(day); month.setUTCDate(1);
        return json(await database(async tx => {
          const current = control((await tx`SELECT paused,reason,updated_at FROM control WHERE id=1`)[0]);
          const rows = await tx`SELECT status,COUNT(*)::integer AS count FROM posts GROUP BY status`;
          const counts = Object.fromEntries(POST_STATES.map(s => [s, 0]));
          for (const row of rows) if (POST_STATES.includes(row.status)) counts[row.status] = numeric(row.count);
          return { control: current, counts, usage: { day: await usage(tx, iso(day)), month: await usage(tx, iso(month)) },
            observed_at: now.toISOString(), timezone: "Asia/Shanghai", usage_timezone: "UTC", schedule: await schedule(env, now) };
        }));
      }
      if (request.method === "GET" && url.pathname === "/api/posts") {
        const status = url.searchParams.get("status") || "ready";
        if (!["ready", "queued", "published"].includes(status) || [...url.searchParams.keys()].some(k => k !== "status") || url.searchParams.getAll("status").length > 1) throw new HttpError(400, "不支持的帖子状态");
        return json(await database(async tx => {
          const rows = await tx`SELECT p.id,p.text,p.status,p.quality_score,p.value_score,p.generated_at,p.expires_at,p.due_at,p.submitted_at,p.published_at,p.evidence_json,t.label AS topic
            FROM posts p JOIN topics t ON t.id=p.topic_id WHERE p.status=${status} ORDER BY p.generated_at DESC LIMIT 50`;
          return { status, posts: rows.map(r => ({ id: clean(r.id, 128), topic: clean(r.topic, 1000), text: clean(r.text, null), status: r.status,
            quality_score: numeric(r.quality_score), value_score: numeric(r.value_score), generated_at: stamp(r.generated_at), expires_at: stamp(r.expires_at), due_at: stamp(r.due_at), submitted_at: stamp(r.submitted_at), published_at: stamp(r.published_at), ...postMedia(r.evidence_json, r.text, r.status) })) };
        }));
      }
      if (request.method === "GET" && url.pathname === "/api/runs") return json(await database(async tx => ({
        runs: runs(await tx`SELECT id,status,started_at,finished_at,stats_json FROM runs ORDER BY started_at DESC LIMIT 30`), observed_at: new Date(clock()).toISOString(),
      })));
      if (request.method === "GET" && url.pathname === "/api/trends") {
        if (url.search) throw new HttpError(400, "不支持的查询参数");
        const expected = trackingConfig(env), now = clock();
        if (expected.enabled && expected.backend === "agent_reach") return json(await database(async tx => {
          // Inspect the latest attempt, including failures; never hide a new
          // failure behind an older successful sample. This endpoint never reads X.
          const rows = await tx`SELECT status,stats_json FROM runs WHERE bucket LIKE 'x-agent-reach:%' ORDER BY started_at DESC,id DESC LIMIT 1`;
          if (!rows.length) return {result:sanitizeAgentTrends(null,now,expected)};
          const row=rows[0];
          if (!['x_agent_reach_complete','x_agent_reach_failed'].includes(row.status))
            return {result:{status:'collecting',scope:expected.scope,observed_at:null,records:[]}};
          let raw;try{if(typeof row.stats_json!=='string'||row.stats_json.length>6000000)throw Error();raw=JSON.parse(row.stats_json).x_trends;}catch{}
          const result=sanitizeAgentTrends(raw || {},now,expected);
          if (row.status==='x_agent_reach_failed' && result.status==='sampled') return {result:{status:'invalid_snapshot',scope:expected.scope,observed_at:null,records:[]}};
          return {result};
        }));
        if (!expected.enabled) return json({ result: sanitizeTrends(null, now, expected) });
        return json(await database(async tx => {
          const rows = await tx`SELECT stats_json FROM runs WHERE status='x_trends_complete' AND bucket LIKE 'x-tracker:%' ORDER BY finished_at DESC LIMIT 5`;
          let result = sanitizeTrends(null, now, expected);
          for (const row of rows) {
            if (typeof row.stats_json !== "string" || row.stats_json.length > 6000000) continue;
            let report; try { report = JSON.parse(row.stats_json).x_trends; } catch { continue; }
            const checked = sanitizeTrends(report, now, expected);
            if (checked.status === "sampled") { result = checked; break; }
            if (result.status === "not_sampled") result = checked;
          }
          return { result };
        }));
      }
      if (request.method === "POST" && url.pathname === "/api/control") {
        if (url.search || request.headers.get("Origin") !== settings.origin || !safeEqual(request.headers.get("X-CSRF-Token"), session.csrf_token)
            || request.headers.get("Content-Type")?.split(";")[0].trim() !== "application/json"
            || request.headers.get("Sec-Fetch-Site") && request.headers.get("Sec-Fetch-Site") !== "same-origin") throw new HttpError(403, "操作校验未通过，请刷新登录状态");
        if (Number(request.headers.get("Content-Length")) > 1024) throw new HttpError(400, "请求过大");
        const body = await limitedBody(request, 1024);
        let payload; try { payload = JSON.parse(body); } catch { throw new HttpError(400, "请求格式错误"); }
        if (!payload || Array.isArray(payload) || Object.keys(payload).length !== 1 || !["pause", "resume"].includes(payload.action)) throw new HttpError(400, "不支持的操作");
        return json(await database(async tx => {
          const lock = await tx`SELECT pg_try_advisory_xact_lock(${739102445}) AS acquired`;
          if (lock[0]?.acquired !== true) throw new HttpError(409, "自动任务正在运行，请稍后手动重试", "worker_active");
          if (payload.action === "resume") {
            const pending = await tx`SELECT COUNT(*)::integer AS unresolved FROM posts WHERE status IN ('sending','uncertain')`;
            if (pending[0]?.unresolved !== 0) throw new HttpError(409, "存在提交结果未确认的帖子，核对后才能恢复", "unresolved_posts");
          }
          const paused = payload.action === "pause" ? 1 : 0, now = iso(new Date(clock()));
          const reason = paused ? "Owner paused new submissions from remote console" : "Owner resumed new submissions from remote console";
          const updated = await tx`UPDATE control SET paused=${paused},reason=${reason},updated_at=${now} WHERE id=1 RETURNING paused,reason,updated_at`;
          const result = control(updated[0]);
          await tx`INSERT INTO events(id,created_at,severity,event_type,message) VALUES(${crypto.randomUUID()},${now},'info','remote_console_control',${reason})`;
          return { control: result, notice: "只控制新的提交；Buffer 已排队帖子仍按原计划处理。" };
        }, true));
      }
      if (url.pathname.startsWith("/api/")) throw new HttpError(404, "接口不存在");
      if (request.method !== "GET" || !["/", "/index.html", "/app.js", "/style.css", "/owned-media-template.json"].includes(url.pathname) || !env.ASSETS?.fetch) throw new HttpError(404, "页面不存在");
      return protect(await env.ASSETS.fetch(request));
    } catch (error) {
      const status = error instanceof HttpError ? error.status : 503;
      return json({ error: error instanceof HttpError ? error.message : "服务暂不可用，请稍后刷新",
        ...(error instanceof HttpError && error.code ? { code: error.code } : {}), ...(status === 401 ? { login_url: "/" } : {}) }, status);
    }
  } };
}
export default createWorker();
