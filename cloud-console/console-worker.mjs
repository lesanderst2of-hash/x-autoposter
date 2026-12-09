/* Owner-only posting and analytics console. */
import base, { accessVerifier } from './worker.mjs';
import { createAnalyticsConsole } from './analytics-console.mjs';
import { createStudioConsole } from './studio-console.mjs';
import { createCentralConsole } from './central-console.mjs';
import { createMediaService } from './central-media.mjs';
export { PostboxMediaStore } from './central-media.mjs';

export function createConsole({base: posting = base, authenticate = accessVerifier(), ...options} = {}) {
  const existing = createAnalyticsConsole({base: posting, authenticate, ...options});
  const studio = createStudioConsole({base: existing, authenticate, ...options});
  return createMediaService({base: createCentralConsole({base: studio, authenticate, ...options})});
}
export default createConsole();
