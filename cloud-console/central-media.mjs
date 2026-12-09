/* Private media gateway. Disabled until its storage and secret are explicitly provisioned.
 * R2 conditional writes / consistency checked 2026-10-26:
 * https://developers.cloudflare.com/r2/api/workers/workers-api-reference/
 * Nonce keys use atomic If-None-Match:*; do not replace this with get-then-put or KV.
 * A bucket lifecycle rule may remove __central_nonces/ after 1 day. Media objects
 * have no automatic deletion: the central reference ledger must authorize cleanup.
 * SQLite Durable Object adapter uses the same handler/protocol, not a second
 * authorization surface. Each asset's metadata/chunks commit in one transaction.
 * https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/
 */
const encoder = new TextEncoder();
const KEY = /^[a-f0-9]{64}\.(png|jpg|webp)$/;
const HEX = /^[a-f0-9]{64}$/;
const NONCE = /^[a-f0-9]{32}$/;
const MAX_BYTES = 8_000_000;
// Below 64 KiB even with structured-clone overhead; 8 MB needs at most 125
// values, within the storage multi-key API's 128-key batch limit.
const CHUNK_BYTES = 64_000;
const MAX_CHUNKS = Math.ceil(MAX_BYTES / CHUNK_BYTES);
const STORE_NAME = 'postbox-media-v1';
const MAX_URL_SECONDS = 30 * 86400;
const MAX_RETAIN_SECONDS = 366 * 86400;
const MIME = {png: 'image/png', jpg: 'image/jpeg', webp: 'image/webp'};
const emptyHash = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855';

function headers(extra = {}) {
  return {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer', 'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'", ...extra};
}
function json(code, status, details = {}) {
  return new Response(JSON.stringify({code, ...details}), {status, headers: headers({'Content-Type': 'application/json'})});
}
function seconds(value) {
  return typeof value === 'string' && /^[1-9][0-9]{0,11}$/.test(value) && Number.isSafeInteger(Number(value)) ? Number(value) : null;
}
function origin(value) {
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== 'https:' || parsed.username || parsed.password || parsed.search || parsed.hash ||
        parsed.pathname !== '/' || parsed.port || parsed.hostname === 'localhost' || parsed.hostname.includes(':') ||
        /^\d+(?:\.\d+){3}$/.test(parsed.hostname) || parsed.hostname.endsWith('.local')) return null;
    return parsed.origin;
  } catch { return null; }
}
function configuredOrigin(env) {
  const configuredOrigin = origin(env.CENTRAL_MEDIA_ORIGIN);
  return env.CENTRAL_MEDIA_ENABLED === 'true' && configuredOrigin &&
    typeof env.CENTRAL_MEDIA_HMAC_SECRET === 'string' && env.CENTRAL_MEDIA_HMAC_SECRET.length >= 32 &&
    env.CENTRAL_MEDIA_HMAC_SECRET.length <= 512 && !/[^\x21-\x7e]/.test(env.CENTRAL_MEDIA_HMAC_SECRET)
    ? configuredOrigin : null;
}
function config(env) {
  return configuredOrigin(env) && env.CENTRAL_MEDIA_BUCKET && typeof env.CENTRAL_MEDIA_BUCKET.put === 'function' &&
    typeof env.CENTRAL_MEDIA_BUCKET.get === 'function' && typeof env.CENTRAL_MEDIA_BUCKET.head === 'function' &&
    typeof env.CENTRAL_MEDIA_BUCKET.delete === 'function' ? configuredOrigin(env) : null;
}
async function sha256(data) {
  return [...new Uint8Array(await crypto.subtle.digest('SHA-256', data))].map(x => x.toString(16).padStart(2, '0')).join('');
}
async function sign(secret, value) {
  const key = await crypto.subtle.importKey('raw', encoder.encode(secret), {name: 'HMAC', hash: 'SHA-256'}, false, ['sign']);
  return [...new Uint8Array(await crypto.subtle.sign('HMAC', key, encoder.encode(value)))].map(x => x.toString(16).padStart(2, '0')).join('');
}
function equal(left, right) {
  if (!HEX.test(left ?? '') || !HEX.test(right ?? '')) return false;
  let different = 0;
  for (let i = 0; i < 64; i++) different |= left.charCodeAt(i) ^ right.charCodeAt(i);
  return different === 0;
}
export function privateCanonical(method, path, timestamp, nonce, bodyHash, mime, retainUntil) {
  return ['central-media-v1', method, path, timestamp, nonce, bodyHash, mime, retainUntil].join('\n');
}
export function readCanonical(key, expires) {
  return ['central-media-read-v1', key, expires].join('\n');
}
async function boundedBody(request, maximum) {
  const length = request.headers.get('Content-Length');
  if (length !== null && (!/^(0|[1-9][0-9]*)$/.test(length) || Number(length) > maximum)) throw Error('body_limit');
  if (!request.body) return new Uint8Array();
  const reader = request.body.getReader(), chunks = [];
  let size = 0;
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > maximum) { await reader.cancel(); throw Error('body_limit'); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const result = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { result.set(chunk, offset); offset += chunk.byteLength; }
  return result;
}
function magic(data, extension) {
  if (extension === 'png') return data.length >= 8 && [137,80,78,71,13,10,26,10].every((v,i) => data[i] === v);
  if (extension === 'jpg') return data.length >= 3 && data[0] === 255 && data[1] === 216 && data[2] === 255;
  return data.length >= 12 && String.fromCharCode(...data.slice(0,4)) === 'RIFF' && String.fromCharCode(...data.slice(8,12)) === 'WEBP';
}
function objectMetadata(object, key) {
  const hash = key.slice(0,64), extension = key.split('.')[1];
  const retained = seconds(object?.customMetadata?.retain_until);
  return object && object.size > 0 && object.size <= MAX_BYTES && retained &&
    object.customMetadata?.sha256 === hash && object.httpMetadata?.contentType === MIME[extension] ? retained : null;
}
async function privateRequest(request, env, url, key, now) {
  if (!['PUT', 'DELETE'].includes(request.method) || url.search) return json('media_request_invalid', 400);
  const h = request.headers, timestamp = h.get('X-Media-Timestamp'), nonce = h.get('X-Media-Nonce');
  const bodyHash = h.get('X-Media-Sha256'), signature = h.get('X-Media-Signature');
  const mime = request.method === 'PUT' ? h.get('Content-Type') : '';
  const retainUntil = request.method === 'PUT' ? h.get('X-Media-Retain-Until') : '';
  const ts = seconds(timestamp), retain = request.method === 'PUT' ? seconds(retainUntil) : 0;
  if (!ts || Math.abs(now - ts) > 300 || !NONCE.test(nonce ?? '') || !HEX.test(bodyHash ?? '') ||
      !HEX.test(signature ?? '') || (request.method === 'PUT' &&
        (mime !== MIME[key.split('.')[1]] || !retain || retain <= now || retain > now + MAX_RETAIN_SECONDS)) ||
      (request.method === 'DELETE' && bodyHash !== emptyHash)) return json('media_auth_failed', 403);
  const expected = await sign(env.CENTRAL_MEDIA_HMAC_SECRET,
    privateCanonical(request.method, url.pathname, timestamp, nonce, bodyHash, mime, retainUntil));
  if (!equal(expected, signature)) return json('media_auth_failed', 403);
  let data;
  try { data = await boundedBody(request, request.method === 'PUT' ? MAX_BYTES : 0); }
  catch { return json('media_body_limit', 413); }
  if (await sha256(data) !== bodyHash || (request.method === 'PUT' &&
      (bodyHash !== key.slice(0,64) || !magic(data, key.split('.')[1])))) return json('media_integrity_failed', 422);
  // Strongly consistent conditional write atomically consumes each signed nonce.
  const nonceKey = '__central_nonces/' + new Date(ts * 1000).toISOString().slice(0,10) + '/' + nonce;
  const claim = await env.CENTRAL_MEDIA_BUCKET.put(nonceKey, String(ts),
    {onlyIf: new Headers({'If-None-Match': '*'})});
  if (claim === null) return json('media_request_replayed', 409);
  if (!claim) return json('media_storage_unavailable', 503);
  const storageKey = 'central_media/' + key;
  if (request.method === 'DELETE') {
    await env.CENTRAL_MEDIA_BUCKET.delete(storageKey);
    if (await env.CENTRAL_MEDIA_BUCKET.head(storageKey) !== null) return json('media_delete_unconfirmed', 503);
    return json('media_deleted', 200, {key});
  }
  const options = {onlyIf: new Headers({'If-None-Match': '*'}), sha256: bodyHash,
    httpMetadata: {contentType: mime, cacheControl: 'private, no-store'},
    customMetadata: {sha256: bodyHash, retain_until: retainUntil}};
  const stored = await env.CENTRAL_MEDIA_BUCKET.put(storageKey, data, options);
  if (stored === null) {
    const existing = await env.CENTRAL_MEDIA_BUCKET.head(storageKey);
    const retained = objectMetadata(existing, key);
    if (!retained || retained < retain || existing.size !== data.byteLength) return json('media_object_conflict', 409);
    return json('media_stored', 200, {key, sha256: bodyHash, size_bytes: data.byteLength, retain_until: retained});
  }
  if (!stored) return json('media_storage_unavailable', 503);
  return json('media_stored', 201, {key, sha256: bodyHash, size_bytes: data.byteLength, retain_until: retain});
}
async function readRequest(request, env, url, key, now) {
  if (!['GET', 'HEAD'].includes(request.method)) return json('media_request_invalid', 405);
  if (url.searchParams.size !== 2 || url.searchParams.getAll('expires').length !== 1 ||
      url.searchParams.getAll('signature').length !== 1) return json('media_auth_failed', 403);
  const expires = url.searchParams.get('expires'), signature = url.searchParams.get('signature');
  const expiry = seconds(expires);
  if (!expiry || expiry <= now || expiry > now + MAX_URL_SECONDS || !HEX.test(signature ?? '') ||
      !equal(signature, await sign(env.CENTRAL_MEDIA_HMAC_SECRET, readCanonical(key, expires)))) return json('media_auth_failed', 403);
  const object = await env.CENTRAL_MEDIA_BUCKET.get('central_media/' + key);
  if (object === null) return json('media_not_found', 404);
  const retained = objectMetadata(object, key);
  if (!retained || retained < expiry || retained <= now || !object.body) return json('media_object_invalid', 503);
  const data = new Uint8Array(await object.arrayBuffer());
  if (data.byteLength > MAX_BYTES || data.byteLength !== object.size || await sha256(data) !== key.slice(0,64)) return json('media_integrity_failed', 503);
  const responseHeaders = headers({'Content-Type': MIME[key.split('.')[1]], 'Content-Length': String(data.byteLength),
    'Content-Disposition': `inline; filename="${key}"`, ETag: `"${key.slice(0,64)}"`});
  return new Response(request.method === 'HEAD' ? null : data, {status: 200, headers: responseHeaders});
}
export async function handleMediaRequest(request, env, {now = Date.now} = {}) {
  const url = new URL(request.url);
  if (!url.pathname.startsWith('/internal/central-media/') && !url.pathname.startsWith('/central-media/')) return null;
  const parts = url.pathname.match(/^\/(internal\/central-media|central-media)\/([^/]+)$/);
  if (!parts || !KEY.test(parts[2])) return json('media_request_invalid', 400);
  const configuredOrigin = config(env);
  if (!configuredOrigin) return json('media_disabled', 503);
  if (url.origin !== configuredOrigin) return json('media_auth_failed', 403);
  const timestamp = Math.floor(now() / 1000);
  try {
    return parts[1] === 'internal/central-media' ? await privateRequest(request, env, url, parts[2], timestamp)
      : await readRequest(request, env, url, parts[2], timestamp);
  } catch { return json('media_storage_unavailable', 503); }
}

function storageKind(key) {
  if (key.startsWith('central_media/') && KEY.test(key.slice(14))) return 'asset';
  if (/^__central_nonces\/\d{4}-\d{2}-\d{2}\/[a-f0-9]{32}$/.test(key)) return 'nonce';
  throw Error('media_storage_key_invalid');
}
function metadataKey(key) { return 'meta:' + key; }
function chunkKey(key, index) { return 'chunk:' + key + ':' + String(index).padStart(3, '0'); }
function checkedMetadata(value, key) {
  const kind = storageKind(key);
  if (!value || value.version !== 1 || value.key !== key || !Number.isSafeInteger(value.size) ||
      value.size < 1 || value.size > (kind === 'asset' ? MAX_BYTES : 12) || !HEX.test(value.etag ?? '') ||
      value.chunkCount !== Math.ceil(value.size / CHUNK_BYTES) || value.chunkCount > MAX_CHUNKS ||
      encoder.encode(JSON.stringify(value)).byteLength > 4096) throw Error('media_storage_metadata_invalid');
  if (kind === 'asset') {
    const file = key.slice(14);
    if (value.etag !== file.slice(0, 64) || value.customMetadata?.sha256 !== value.etag ||
        !seconds(value.customMetadata?.retain_until) ||
        value.httpMetadata?.contentType !== MIME[file.split('.')[1]] ||
        value.httpMetadata?.cacheControl !== 'private, no-store') throw Error('media_storage_metadata_invalid');
  } else if (value.httpMetadata !== null || value.customMetadata !== null) throw Error('media_storage_metadata_invalid');
  return value;
}
function objectInfo(value) {
  return {key: value.key, size: value.size, etag: value.etag,
    httpMetadata: value.httpMetadata, customMetadata: value.customMetadata};
}
class DurableMediaBucket {
  constructor(storage) { this.storage = storage; }
  async put(key, value, options = {}) {
    const kind = storageKind(key);
    if (!(options.onlyIf instanceof Headers) || [...options.onlyIf].length !== 1 ||
        options.onlyIf.get('If-None-Match') !== '*') throw Error('media_storage_condition_required');
    const data = typeof value === 'string' ? encoder.encode(value) :
      value instanceof Uint8Array ? value.slice() : null;
    if (!data || data.byteLength < 1 || data.byteLength > (kind === 'asset' ? MAX_BYTES : 12))
      throw Error('media_storage_body_invalid');
    const hash = await sha256(data);
    if (kind === 'asset' && (options.sha256 !== hash || key.slice(14, 78) !== hash))
      throw Error('media_storage_checksum_invalid');
    if (kind === 'nonce' && (typeof value !== 'string' || !seconds(value) ||
        Object.keys(options).some(name => name !== 'onlyIf'))) throw Error('media_storage_nonce_invalid');
    const metadata = checkedMetadata({version: 1, key, size: data.byteLength,
      chunkCount: Math.ceil(data.byteLength / CHUNK_BYTES), etag: hash,
      httpMetadata: kind === 'asset' ? options.httpMetadata : null,
      customMetadata: kind === 'asset' ? options.customMetadata : null}, key);
    return this.storage.transaction(async txn => {
      if (await txn.get(metadataKey(key)) !== undefined) return null;
      // No external I/O or hash computation inside this retryable transaction.
      for (let index = 0; index < metadata.chunkCount; index++)
        await txn.put(chunkKey(key, index), data.slice(index * CHUNK_BYTES, (index + 1) * CHUNK_BYTES));
      await txn.put(metadataKey(key), metadata);
      return objectInfo(metadata);
    });
  }
  async load(key) {
    storageKind(key);
    return this.storage.transaction(async txn => {
      const value = await txn.get(metadataKey(key));
      if (value === undefined) return null;
      const metadata = checkedMetadata(value, key);
      const keys = Array.from({length: metadata.chunkCount}, (_, index) => chunkKey(key, index));
      const chunks = await txn.get(keys), data = new Uint8Array(metadata.size);
      for (let index = 0; index < keys.length; index++) {
        const chunk = chunks.get(keys[index]);
        const length = Math.min(CHUNK_BYTES, metadata.size - index * CHUNK_BYTES);
        if (!(chunk instanceof Uint8Array) || chunk.byteLength !== length)
          throw Error('media_storage_chunk_invalid');
        data.set(chunk, index * CHUNK_BYTES);
      }
      return {metadata, data};
    });
  }
  async head(key) {
    const value = await this.load(key);
    return value === null ? null : objectInfo(value.metadata);
  }
  async get(key) {
    const value = await this.load(key);
    return value === null ? null : {...objectInfo(value.metadata), body: value.data,
      arrayBuffer: async () => value.data.slice().buffer};
  }
  async delete(key) {
    const kind = storageKind(key);
    await this.storage.transaction(async txn => {
      const keys = [metadataKey(key), ...Array.from({length: kind === 'asset' ? MAX_CHUNKS : 1},
        (_, index) => chunkKey(key, index))];
      await txn.delete(keys);
    });
  }
}

export class PostboxMediaStore {
  constructor(state, env) {
    this.bucket = new DurableMediaBucket(state.storage);
    this.env = {...env, CENTRAL_MEDIA_STORAGE: undefined, CENTRAL_MEDIA_BUCKET: this.bucket};
  }
  async fetch(request) {
    return await handleMediaRequest(request, this.env) ?? json('media_request_invalid', 404);
  }
}

export function createMediaService({base, now = Date.now} = {}) {
  return {async fetch(request, env, context) {
    const url = new URL(request.url);
    if (env.CENTRAL_MEDIA_STORAGE !== undefined &&
        (url.pathname.startsWith('/internal/central-media/') || url.pathname.startsWith('/central-media/'))) {
      const parts = url.pathname.match(/^\/(internal\/central-media|central-media)\/([^/]+)$/);
      if (!parts || !KEY.test(parts[2])) return json('media_request_invalid', 400);
      const expected = configuredOrigin(env);
      if (!expected) return json('media_disabled', 503);
      if (url.origin !== expected) return json('media_auth_failed', 403);
      try {
        const namespace = env.CENTRAL_MEDIA_STORAGE;
        return await namespace.get(namespace.idFromName(STORE_NAME)).fetch(request);
      } catch { return json('media_storage_unavailable', 503); }
    }
    return await handleMediaRequest(request, env, {now}) ?? base.fetch(request, env, context);
  }};
}
