import test from 'node:test';
import assert from 'node:assert/strict';
import {createHash, createHmac} from 'node:crypto';
import {createMediaService, handleMediaRequest, PostboxMediaStore, privateCanonical, readCanonical} from '../central-media.mjs';

const ORIGIN = 'https://media.example.com', SECRET = 'test-secret-with-at-least-32-characters';
const NOW = Date.parse('2026-10-26T12:00:00Z'), TS = Math.floor(NOW / 1000), RETAIN = TS + 7 * 86400;
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jY5kAAAAASUVORK5CYII=', 'base64');
const sha = data => createHash('sha256').update(data).digest('hex');
const sign = value => createHmac('sha256', SECRET).update(value).digest('hex');
const KEY = sha(PNG) + '.png';
let counter = 1;
class Bucket {
  constructor() { this.records = new Map(); this.writes = []; }
  async put(key, value, options = {}) {
    if (options.onlyIf?.get('If-None-Match') === '*' && this.records.has(key)) return null;
    const data = typeof value === 'string' ? new TextEncoder().encode(value) : new Uint8Array(value);
    const object = {key, size: data.byteLength, httpMetadata: options.httpMetadata,
      customMetadata: options.customMetadata, data, etag: sha(data)};
    this.records.set(key, object); this.writes.push([key, options]);
    return object;
  }
  async head(key) { return this.records.get(key) ?? null; }
  async get(key) {
    const object = this.records.get(key);
    return object ? {...object, body: new Response(object.data).body,
      arrayBuffer: async () => object.data.slice().buffer} : null;
  }
  async delete(key) { this.records.delete(key); }
}
function fixture() {
  const bucket = new Bucket();
  const env = {CENTRAL_MEDIA_ENABLED: 'true', CENTRAL_MEDIA_ORIGIN: ORIGIN,
    CENTRAL_MEDIA_HMAC_SECRET: SECRET, CENTRAL_MEDIA_BUCKET: bucket};
  return {bucket, env, send: request => handleMediaRequest(request, env, {now: () => NOW})};
}
function request({method = 'PUT', data = PNG, nonce = String(counter++).padStart(32, '0'),
                  timestamp = TS, retain = RETAIN, key = KEY, urlOrigin = ORIGIN} = {}) {
  const path = '/internal/central-media/' + key, mime = method === 'PUT' ? 'image/png' : '';
  if (method === 'DELETE') { data = new Uint8Array(); retain = ''; }
  const bodyHash = sha(data), signature = sign(privateCanonical(method, path, timestamp, nonce, bodyHash, mime, retain));
  return new Request(urlOrigin + path, {method, body: data,
    headers: {'Content-Type': mime, 'X-Media-Timestamp': String(timestamp), 'X-Media-Nonce': nonce,
      'X-Media-Sha256': bodyHash, 'X-Media-Signature': signature, 'X-Media-Retain-Until': String(retain)}});
}
function read({key = KEY, expiry = TS + 86400, method = 'GET', extra = ''} = {}) {
  return new Request(ORIGIN + '/central-media/' + key + '?expires=' + expiry + '&signature=' +
    sign(readCanonical(key, expiry)) + extra, {method});
}
test('unrelated console routes delegate without media resources', async () => {
  const app = createMediaService({base: {fetch: async () => new Response('console')}});
  assert.equal(await (await app.fetch(new Request(ORIGIN + '/central'), {})).text(), 'console');
});
test('default disabled does not access R2 or expose settings', async () => {
  const response = await handleMediaRequest(request(), {});
  assert.equal(response.status, 503); assert.equal((await response.json()).code, 'media_disabled');
});
test('valid upload is immutable, signed, bounded and uses atomic nonce/object writes', async () => {
  const {bucket, send} = fixture(), result = await send(request());
  assert.equal(result.status, 201);
  assert.deepEqual(await result.json(), {code: 'media_stored', key: KEY, sha256: sha(PNG), size_bytes: PNG.length, retain_until: RETAIN});
  assert.equal(bucket.writes.length, 2);
  assert.ok(bucket.writes[0][0].startsWith('__central_nonces/2026-10-26/'));
  assert.equal(bucket.writes[0][1].onlyIf.get('If-None-Match'), '*');
  assert.equal(bucket.writes[1][1].onlyIf.get('If-None-Match'), '*');
  assert.equal(bucket.writes[1][1].sha256, sha(PNG));
  assert.match(result.headers.get('Cache-Control'), /no-store/);
});
test('two concurrent exact signed requests execute one mutation only', async () => {
  const {bucket, send} = fixture(), first = request(), second = first.clone();
  const responses = await Promise.all([send(first), send(second)]);
  assert.deepEqual(responses.map(r => r.status).sort(), [201,409]);
  assert.equal(bucket.writes.filter(([key]) => key.startsWith('central_media/')).length, 1);
});
test('fresh signed retry can read existing immutable object without replacing it', async () => {
  const {bucket, send} = fixture(); await send(request());
  assert.equal((await send(request())).status, 200);
  assert.equal(bucket.writes.filter(([key]) => key.startsWith('central_media/')).length, 1);
  assert.equal((await send(request({retain: RETAIN + 1}))).status, 409);
});
test('private signature covers method, timestamp, nonce, body hash, MIME and retention', async () => {
  for (const [name, value] of [['X-Media-Signature','f'.repeat(64)], ['Content-Type','image/jpeg'],
      ['X-Media-Retain-Until',String(RETAIN+1)], ['X-Media-Nonce','f'.repeat(32)], ['X-Media-Sha256','f'.repeat(64)]]) {
    const {bucket, send} = fixture(), valid = request(), headers = new Headers(valid.headers); headers.set(name,value);
    const result = await send(new Request(valid,{headers}));
    assert.equal(result.status,403,name); assert.equal(bucket.writes.length,0);
  }
});
test('expired/future timestamp and wrong origin are rejected before storage', async () => {
  for (const options of [{timestamp:TS-301},{timestamp:TS+301},{urlOrigin:'https://other.example.com'}]) {
    const {bucket,send}=fixture();assert.equal((await send(request(options))).status,403);assert.equal(bucket.writes.length,0);
  }
});
test('malformed route, encoded traversal, extra query and unsupported method fail closed', async () => {
  const {send} = fixture();
  for (const path of ['/central-media/../secret','/central-media/%2e%2e%2fsecret','/central-media/a.png',
                      '/internal/central-media/' + KEY + '/extra']) {
    const result = await send(new Request(ORIGIN + path));
    if (result) assert.equal(result.status,400);
  }
  const valid = request();
  assert.equal((await send(new Request(valid.url+'?x=1', valid))).status,400);
});
test('valid HMAC cannot upload nonimage bytes or mismatched content address', async () => {
  const {bucket,send}=fixture();
  assert.equal((await send(request({data:Buffer.from('not an image'),key:sha('not an image')+'.png'}))).status,422);
  assert.equal((await send(request({key:'a'.repeat(64)+'.png'}))).status,422);
  assert.equal(bucket.writes.length,0);
});
test('large declared body rejected before nonce/storage', async () => {
  const {bucket,send}=fixture(), valid=request(), headers=new Headers(valid.headers);headers.set('Content-Length','8000001');
  assert.equal((await send(new Request(valid,{headers}))).status,413);assert.equal(bucket.writes.length,0);
});
test('signed public GET and HEAD return exactly hashed bytes with no-store', async () => {
  const {send}=fixture();await send(request());
  const result=await send(read()); assert.equal(result.status,200);
  assert.deepEqual(Buffer.from(await result.arrayBuffer()),PNG);
  assert.equal(result.headers.get('Content-Type'),'image/png'); assert.match(result.headers.get('Cache-Control'),/no-store/);
  assert.equal(result.headers.get('Access-Control-Allow-Origin'),null);
  const head=await send(read({method:'HEAD'}));assert.equal(head.status,200);assert.equal(await head.text(),'');
  assert.equal(head.headers.get('Content-Length'),String(PNG.length));
});
test('signed URL expires, cannot extend past retention or carry extra/duplicate params', async () => {
  const {send}=fixture();await send(request());
  for(const options of [{expiry:TS},{expiry:TS+31*86400},{expiry:RETAIN+1},{extra:'&x=1'},{extra:'&expires=1'}])
    assert.ok([403,503].includes((await send(read(options))).status));
  const valid=read(), tampered=new URL(valid.url);tampered.searchParams.set('signature','f'.repeat(64));
  assert.equal((await send(new Request(tampered))).status,403);
});
test('remote content/metadata corruption blocks delivery instead of serving a stale approved hash', async () => {
  const {bucket,send}=fixture();await send(request());const object=bucket.records.get('central_media/'+KEY);
  object.data=Buffer.from('broken');object.size=object.data.length;
  assert.equal((await send(read())).status,503);
});
test('private delete requires its own signed nonce and verifies absence', async () => {
  const {bucket,send}=fixture();await send(request());
  const result=await send(request({method:'DELETE'}));assert.equal(result.status,200);
  assert.equal(bucket.records.has('central_media/'+KEY),false);assert.equal((await send(read())).status,404);
});
test('storage exceptions are sanitized and no automatic retry occurs', async () => {
  const {bucket,send}=fixture();let calls=0;bucket.put=async()=>{calls++;throw Error('private credentials');};
  const result=await send(request());assert.equal(result.status,503);assert.doesNotMatch(await result.text(),/private credentials/);assert.equal(calls,1);
});
test('real workerd and local R2 honor atomic nonce claim and immutable media checksum', async t => {
  const {Miniflare, convertV4MiniflareOptions} = await import('miniflare');
  const {build} = await import('esbuild');
  const {fileURLToPath} = await import('node:url');
  const root = fileURLToPath(new URL('../', import.meta.url));
  const bundled = await build({stdin: {contents:
    `import {handleMediaRequest} from './central-media.mjs'; export default {fetch(request,env){return handleMediaRequest(request,env,{now:()=>${NOW}})}};`,
    resolveDir: root}, bundle: true, write: false, format: 'esm', platform: 'neutral', logLevel: 'silent'});
  const mf = new Miniflare(convertV4MiniflareOptions({workers: [{name: 'central-media-offline',
    modules: true, script: bundled.outputFiles[0].text, compatibilityDate: '2026-10-06',
    r2Buckets: ['CENTRAL_MEDIA_BUCKET'], bindings: {CENTRAL_MEDIA_ENABLED: 'true',
      CENTRAL_MEDIA_ORIGIN: ORIGIN, CENTRAL_MEDIA_HMAC_SECRET: SECRET}}]}));
  t.after(() => mf.dispose());
  await mf.ready;
  const worker = await mf.getWorker('central-media-offline');
  const input = request(), duplicate = input.clone();
  const result = await Promise.all([worker.fetch(input), worker.fetch(duplicate)]);
  assert.deepEqual(result.map(r => r.status).sort(), [201,409]);
  const downloaded = await worker.fetch(read());
  assert.equal(downloaded.status,200);
  assert.deepEqual(Buffer.from(await downloaded.arrayBuffer()),PNG);
  const bucket = await mf.getR2Bucket('CENTRAL_MEDIA_BUCKET');
  const stored = await bucket.head('central_media/' + KEY);
  assert.equal(stored.customMetadata.sha256, sha(PNG));
  assert.equal(stored.size, PNG.length);
  assert.equal((await worker.fetch(request({method: 'DELETE'}))).status,200);
  assert.equal(await bucket.head('central_media/' + KEY),null);
});

// A transactional, failure-injectable storage fixture. Each callback works on a
// private snapshot and publishes it only after the complete callback succeeds.
class AtomicStorage {
  constructor() { this.records = new Map(); this.tail = Promise.resolve(); this.commits = []; this.failChunk = false; }
  transaction(callback) {
    const result = this.tail.then(async () => {
      const pending = new Map([...this.records].map(([key, value]) => [key, structuredClone(value)]));
      const written = [];
      const txn = {
        get: async key => Array.isArray(key) ? new Map(key.filter(k => pending.has(k)).map(k => [k, structuredClone(pending.get(k))]))
          : structuredClone(pending.get(key)),
        put: async (key, value) => {
          if (this.failChunk && key.startsWith('chunk:central_media/') && key.endsWith(':001')) throw Error('injected write failure');
          pending.set(key, structuredClone(value)); written.push(key);
        },
        delete: async keys => { for (const key of Array.isArray(keys) ? keys : [keys]) pending.delete(key); },
      };
      const value = await callback(txn);
      this.records = pending; this.commits.push(written);
      return value;
    });
    this.tail = result.catch(() => {});
    return result;
  }
}
function durableFixture() {
  const storage = new AtomicStorage(), env = {CENTRAL_MEDIA_ENABLED: 'true', CENTRAL_MEDIA_ORIGIN: ORIGIN,
    CENTRAL_MEDIA_HMAC_SECRET: SECRET};
  const store = new PostboxMediaStore({storage}, env);
  const timestamp = Math.floor(Date.now() / 1000), retain = timestamp + 7 * 86400;
  return {storage, store, env, timestamp, retain,
    send: options => store.fetch(request({timestamp, retain, ...options})),
    read: options => store.fetch(read({expiry: timestamp + 86400, ...options}))};
}
function paddedPng(size) { const result = Buffer.alloc(size); PNG.copy(result); return result; }

test('Durable Object routing keeps fixed namespace identity and disabled mode does not forward', async () => {
  let forwards = 0, identities = [];
  const ns = {idFromName: name => { identities.push(name); return 'fixed-id'; }, get: id => {
    assert.equal(id, 'fixed-id'); return {fetch: async req => { forwards++; return new Response(new URL(req.url).pathname); }};
  }};
  const app = createMediaService({base: {fetch: async () => new Response('console')}});
  const env = {CENTRAL_MEDIA_STORAGE: ns, CENTRAL_MEDIA_ORIGIN: ORIGIN, CENTRAL_MEDIA_HMAC_SECRET: SECRET};
  assert.equal((await app.fetch(request(), env)).status, 503);
  assert.equal(forwards, 0); assert.deepEqual(identities, []);
  assert.equal(await (await app.fetch(new Request(ORIGIN + '/central'), env)).text(), 'console');
  env.CENTRAL_MEDIA_ENABLED = 'true';
  assert.equal((await app.fetch(request(), env)).status, 200);
  assert.equal((await app.fetch(read(), env)).status, 200);
  assert.deepEqual(identities, ['postbox-media-v1', 'postbox-media-v1']);
  assert.equal(forwards, 2);
  assert.equal((await app.fetch(request({urlOrigin: 'https://other.example.com'}), env)).status, 403);
  assert.equal(forwards, 2);
  ns.get = () => { throw Error('private quota detail'); };
  const failed = await app.fetch(read(), env);
  assert.equal(failed.status, 503); assert.doesNotMatch(await failed.text(), /private quota detail/);
});
test('DO adapter commits bounded chunks and metadata together and preserves immutable retention', async () => {
  const f = durableFixture(), image = paddedPng(130_001), key = sha(image) + '.png';
  assert.equal((await f.send({data: image, key})).status, 201);
  const metadata = f.storage.records.get('meta:central_media/' + key);
  assert.equal(metadata.size, image.length); assert.equal(metadata.chunkCount, 3);
  assert.equal(metadata.customMetadata.sha256, sha(image)); assert.equal(metadata.httpMetadata.contentType, 'image/png');
  const commit = f.storage.commits.find(keys => keys.includes('meta:central_media/' + key));
  assert.equal(commit.length, 4);
  for (const [name, value] of f.storage.records) if (name.startsWith('chunk:')) assert.ok(value.byteLength <= 65_536);
  assert.deepEqual(Buffer.from(await (await f.read({key})).arrayBuffer()), image);
  assert.equal((await f.send({data: image, key})).status, 200);
  assert.equal((await f.send({data: image, key, retain: f.retain + 1})).status, 409);
  const fresh = new PostboxMediaStore({storage: f.storage}, f.env);
  assert.equal((await fresh.fetch(read({key, expiry: f.timestamp + 86400}))).status, 200);
});
test('DO transaction serializes concurrent replay and distinct nonce immutable puts', async () => {
  const f = durableFixture(), first = request({timestamp: f.timestamp, retain: f.retain});
  const same = await Promise.all([f.store.fetch(first), f.store.fetch(first.clone())]);
  assert.deepEqual(same.map(r => r.status).sort(), [201, 409]);
  const next = await Promise.all([f.send(), f.send()]);
  assert.deepEqual(next.map(r => r.status).sort(), [200, 200]);
  assert.equal(f.storage.commits.filter(keys => keys.includes('meta:central_media/' + KEY)).length, 1);
});
test('DO failed chunk transaction leaves no partial asset and consumed nonce cannot replay', async () => {
  const f = durableFixture(), image = paddedPng(130_001), key = sha(image) + '.png';
  f.storage.failChunk = true;
  const input = request({timestamp: f.timestamp, retain: f.retain, data: image, key}), duplicate = input.clone();
  assert.equal((await f.store.fetch(input)).status, 503);
  assert.equal([...f.storage.records.keys()].filter(name => name.includes('central_media/')).length, 0);
  assert.equal((await f.read({key})).status, 404);
  f.storage.failChunk = false;
  assert.equal((await f.store.fetch(duplicate)).status, 409);
  assert.equal((await f.send({data: image, key})).status, 201);
});
test('DO partial/mixed chunks, wrong metadata hash and unsupported checksum writes cannot be served', async () => {
  for (const corruption of ['missing', 'mixed', 'metadata']) {
    const f = durableFixture(), image = paddedPng(130_001), key = sha(image) + '.png';
    await f.send({data: image, key});
    const chunk = 'chunk:central_media/' + key + ':001';
    if (corruption === 'missing') f.storage.records.delete(chunk);
    if (corruption === 'mixed') f.storage.records.get(chunk)[0] ^= 1;
    if (corruption === 'metadata') f.storage.records.get('meta:central_media/' + key).customMetadata.sha256 = 'f'.repeat(64);
    assert.equal((await f.read({key})).status, 503, corruption);
  }
  const f = durableFixture();
  await assert.rejects(() => f.store.bucket.put('central_media/' + KEY, PNG, {onlyIf: new Headers({'If-None-Match': '*'}),
    sha256: 'f'.repeat(64), httpMetadata: {contentType: 'image/png', cacheControl: 'private, no-store'},
    customMetadata: {sha256: sha(PNG), retain_until: String(f.retain)}}), /checksum_invalid/);
  assert.equal(f.storage.records.size, 0);
});
test('DO exact 8 MB boundary works in bounded values and oversized input never reaches storage', async () => {
  const f = durableFixture(), image = paddedPng(8_000_000), key = sha(image) + '.png';
  assert.equal((await f.send({data: image, key})).status, 201);
  const metadata = f.storage.records.get('meta:central_media/' + key);
  assert.equal(metadata.chunkCount, 125);
  const response = await f.read({key}); assert.equal(response.status, 200);
  assert.equal(sha(Buffer.from(await response.arrayBuffer())), sha(image));
  const count = f.storage.records.size, oversized = paddedPng(8_000_001);
  assert.equal((await f.send({data: oversized, key: sha(oversized) + '.png'})).status, 413);
  assert.equal(f.storage.records.size, count);
  assert.equal((await f.send({key, method: 'DELETE'})).status, 200);
  assert.equal((await f.read({key})).status, 404);
  assert.equal([...f.storage.records.keys()].filter(name => name.includes('central_media/')).length, 0);
});

test('real workerd SQLite DO persists chunks/nonce across reload, verifies bytes and deletes atomically', async t => {
  const {Miniflare, convertV4MiniflareOptions} = await import('miniflare');
  const {build} = await import('esbuild');
  const {fileURLToPath} = await import('node:url');
  const root = fileURLToPath(new URL('../', import.meta.url));
  // Inspection exists only in this test bundle; the production class exposes
  // the existing authenticated fetch handler and no storage inspection route.
  const bundled = await build({stdin: {contents: `
    import {createMediaService,PostboxMediaStore} from './central-media.mjs';
    export class MediaTestStore extends PostboxMediaStore {
      constructor(state,env){super(state,env);this.state=state;}
      async fetch(request){
        if(new URL(request.url).pathname==='/__inspect'){
          const rows=await this.state.storage.list();
          return Response.json([...rows].map(([key,value])=>({key,bytes:value instanceof Uint8Array?value.byteLength:new TextEncoder().encode(JSON.stringify(value)).byteLength,
            metadata:key.startsWith('meta:')?value:null})));
        }
        return super.fetch(request);
      }
    }
    export default createMediaService({base:{fetch:()=>new Response('console')}});`,
    resolveDir: root}, bundle: true, write: false, format: 'esm', platform: 'neutral', logLevel: 'silent'});
  const options = reload => convertV4MiniflareOptions({workers: [{name: 'central-media-sqlite-offline', modules: true,
    script: bundled.outputFiles[0].text, compatibilityDate: '2026-10-06',
    durableObjects: {CENTRAL_MEDIA_STORAGE: {className: 'MediaTestStore', useSQLite: true}},
    bindings: {CENTRAL_MEDIA_ENABLED: 'true', CENTRAL_MEDIA_ORIGIN: ORIGIN,
      CENTRAL_MEDIA_HMAC_SECRET: SECRET, TEST_RELOAD: String(reload)}}]});
  const mf = new Miniflare(options(0)); t.after(() => mf.dispose()); await mf.ready;
  let worker = await mf.getWorker('central-media-sqlite-offline');
  const timestamp = Math.floor(Date.now() / 1000), retain = timestamp + 7 * 86400;
  const image = paddedPng(8_000_000), key = sha(image) + '.png';
  const input = request({timestamp, retain, data: image, key}), duplicate = input.clone(), persistedReplay = input.clone();
  const responses = await Promise.all([worker.fetch(input), worker.fetch(duplicate)]);
  assert.deepEqual(responses.map(r => r.status).sort(), [201, 409]);
  const namespace = await mf.getDurableObjectNamespace('CENTRAL_MEDIA_STORAGE');
  const stub = namespace.get(namespace.idFromName('postbox-media-v1'));
  const stored = await (await stub.fetch('https://test.invalid/__inspect')).json();
  assert.ok(stored.every(row => row.bytes <= 65_536));
  assert.equal(stored.find(row => row.key === 'meta:central_media/' + key).metadata.chunkCount, 125);
  await mf.setOptions(options(1));
  worker = await mf.getWorker('central-media-sqlite-offline');
  assert.equal((await worker.fetch(persistedReplay)).status, 409);
  const delivered = await worker.fetch(read({key, expiry: timestamp + 86400}));
  assert.equal(delivered.status, 200); assert.deepEqual(Buffer.from(await delivered.arrayBuffer()), image);
  assert.equal((await worker.fetch(request({timestamp, retain, key, method: 'DELETE'}))).status, 200);
  assert.equal((await worker.fetch(read({key, expiry: timestamp + 86400}))).status, 404);
});
