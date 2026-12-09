// Local Miniflare fixture only. Never include in the deployed Worker modules.
import { DiagnosticCounters } from '../../studio-diagnostic-collector.mjs';
export class InspectionCounters extends DiagnosticCounters {
  async inspectForTest() {
    return { data: await this.ctx.storage.get('data') || null,
      seal: await this.ctx.storage.get('seal') || null, alarm: await this.ctx.storage.getAlarm() };
  }
}
export default { fetch() { return new Response(null, { status: 404 }); } };
