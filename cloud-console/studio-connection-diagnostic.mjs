/* Bounded fixed-enum counters only. Never accepts request, identity, body or error objects. */
import { validateDiagnosticEvent, diagnosticWindow, decodeCounter, emptySummary, DIAGNOSTIC_LIMIT } from './studio-diagnostic-core.mjs';
const PROTOCOLS = ['2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05', '2024-10-07'];
const STATES = ['active', 'inactive', 'pending', 'expired', 'window_mismatch', 'invalid_configuration', 'unavailable'];
export function createConnectionDiagnostic(env, ctx, method, protocol, clock = Date.now) {
  const window = diagnosticWindow(env);
  const binding = env?.MCP_DIAGNOSTIC;
  const configured = env?.CONTENT_MCP_DIAGNOSTIC_ENABLED === 'true' && window && binding
    && typeof binding.record === 'function' && typeof binding.read === 'function'
    && typeof ctx?.waitUntil === 'function';
  const active = () => configured && clock() >= window.startMs && clock() < window.endMs;
  // Store only classifiers; unknown method/header values never cross the binding.
  const verb = ['POST', 'GET', 'DELETE'].includes(method) ? method.toLowerCase() : 'other';
  const version = protocol == null ? 'none' : PROTOCOLS.includes(protocol) ? protocol : 'other';
  return Object.freeze({
    record(stage, status, protocolHint = undefined) {
      if (!active()) return;
      const classified = protocolHint === undefined ? version : PROTOCOLS.includes(protocolHint) ? protocolHint : 'other';
      const event = validateDiagnosticEvent({stage, status, method:verb, protocol:classified});
      if (!event) return;
      // Do not await diagnostics or expose their exceptions to the caller/logs.
      try { ctx.waitUntil(Promise.resolve(binding.record(event)).catch(() => {})); } catch {}
    },
    async read() {
      if (!active()) return emptySummary(configured && clock() >= window.endMs ? 'expired' : 'inactive');
      let timer;
      try {
        const raw = await Promise.race([Promise.resolve().then(()=>binding.read()),new Promise(resolve=>{timer=setTimeout(()=>resolve(null),1500);})]);
        if (!raw || !STATES.includes(raw.state)) return emptySummary('unavailable');
        if (raw.state !== 'active') return emptySummary(raw.state);
        if (!Number.isSafeInteger(raw.accepted) || raw.accepted < 0 || raw.accepted > DIAGNOSTIC_LIMIT
            || !Array.isArray(raw.counters) || raw.counters.length > DIAGNOSTIC_LIMIT || raw.end !== window.end) return emptySummary('unavailable');
        const counters = [];
        for (const row of raw.counters) {
          if (!row || Object.keys(row).length !== 5) return emptySummary('unavailable');
          const event = validateDiagnosticEvent({stage:row.stage,status:row.status,method:row.method,protocol:row.protocol});
          const value = event && decodeCounter([event.stage,event.status,event.method,event.protocol].join('|'),row.count);
          if (!value) return emptySummary('unavailable');
          counters.push(value);
        }
        if (counters.reduce((sum,row)=>sum+row.count,0) !== raw.accepted) return emptySummary('unavailable');
        return {...emptySummary('active'),accepted:raw.accepted,end:window.end,counters};
      } catch { return emptySummary('unavailable'); }
      finally { clearTimeout(timer); }
    },
  });
}
