import { DurableObject, WorkerEntrypoint } from 'cloudflare:workers';
import { validateDiagnosticEvent, diagnosticWindow, eventKey, emptySummary, decodeCounter, DIAGNOSTIC_LIMIT } from './studio-diagnostic-core.mjs';

// A separate private Worker owns this namespace. The production MCP Worker gets
// only the service binding, so removing it requires no production DO migration.
export class DiagnosticCounters extends DurableObject {
  constructor(ctx, env) { super(ctx, env); this.ctx = ctx; this.env = env; }
  async #window() {
    const expected = diagnosticWindow(this.env);
    if (!expected) return { state: 'invalid_configuration' };
    let seal = await this.ctx.storage.get('seal');
    if (!seal) {
      seal = { start: expected.start, end: expected.end, closed: false };
      await this.ctx.storage.put('seal', seal);
      if (Date.now() < expected.endMs) await this.ctx.storage.setAlarm(expected.endMs);
    }
    // A later configuration cannot extend or reopen an already sealed window.
    if (seal.start !== expected.start || seal.end !== expected.end) return { state: 'window_mismatch' };
    const now = Date.now();
    if (seal.closed || now >= expected.endMs) {
      await this.#purge(seal); return { state: 'expired' };
    }
    return { state: now < expected.startMs ? 'pending' : 'active', end: expected.end };
  }
  async #purge(seal) {
    await this.ctx.storage.delete('data');
    await this.ctx.storage.put('seal', { start: seal.start, end: seal.end, closed: true });
    await this.ctx.storage.deleteAlarm();
  }
  async record(value) {
    // Do not even inspect arbitrary values until the local fixed-enum validator.
    const event = validateDiagnosticEvent(value);
    if (!event) return { accepted: false, state: 'invalid_event' };
    // On SQLite storage every direct storage operation in this closure belongs
    // to one transaction, including the seal, alarm, total cap and counters.
    return this.ctx.blockConcurrencyWhile(() => this.ctx.storage.transaction(async () => {
      const window = await this.#window();
      if (window.state !== 'active') return { accepted: false, state: window.state };
      const data = await this.ctx.storage.get('data') || { accepted: 0, counters: {} };
      if (data.accepted >= DIAGNOSTIC_LIMIT) return { accepted: false, state: 'limit_reached' };
      const key = eventKey(event);
      data.accepted += 1;
      data.counters[key] = (data.counters[key] || 0) + 1;
      await this.ctx.storage.put('data', data);
      return { accepted: true, state: 'active' };
    }));
  }
  async read() {
    return this.ctx.blockConcurrencyWhile(() => this.ctx.storage.transaction(async () => {
      const window = await this.#window();
      if (window.state !== 'active') return emptySummary(window.state);
      const data = await this.ctx.storage.get('data') || { accepted: 0, counters: {} };
      const counters = Object.entries(data.counters).map(([key, count]) => decodeCounter(key, count)).filter(Boolean);
      return { ...emptySummary('active'), accepted: data.accepted, end: window.end, counters };
    }));
  }
  async alarm() {
    return this.ctx.blockConcurrencyWhile(() => this.ctx.storage.transaction(async () => {
      const seal = await this.ctx.storage.get('seal');
      if (seal && Date.now() < Date.parse(seal.end)) await this.ctx.storage.setAlarm(Date.parse(seal.end));
      else if (seal) await this.#purge(seal);
      else await this.ctx.storage.deleteAll();
    }));
  }
}

export default class PrivateDiagnostic extends WorkerEntrypoint {
  #stub() { return this.env.DIAGNOSTIC_COUNTERS.get(this.env.DIAGNOSTIC_COUNTERS.idFromName('sealed-mcp-diagnostic-window-v1')); }
  async record(value) {
    const event = validateDiagnosticEvent(value);
    if (!event) return { accepted: false, state: 'invalid_event' };
    return this.#stub().record(event);
  }
  async read() { return this.#stub().read(); }
  async fetch() { return new Response(null, { status: 404, headers: { 'Cache-Control': 'no-store' } }); }
}
