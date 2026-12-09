// Only private server observations; never trigger deployments from this endpoint.
const SHA = /^[0-9a-f]{40}$/;
const STATES = new Set(["idle", "debouncing", "validating", "waiting_for_worker", "deployed", "failed", "manual_review_required", "rolled_back", "rollback_failed", "check_failed", "blocked", "interrupted", "superseded"]);
const ERRORS = new Set(["github_unavailable", "credentials_missing", "download_failed", "archive_invalid", "protected_change", "verification_failed", "post_health_failed", "rollback_failed", "interrupted", "configuration_changed", "external_release_change", "baseline_unverified", "configuration_invalid", "worker_state_unknown", "disk_space_low", "cleanup_failed"]);
function stamp(value) {
  if (typeof value !== "string" || value.length > 40 || !/(Z|[+-]\d\d:\d\d)$/.test(value)) return null;
  const at = Date.parse(value); return Number.isFinite(at) ? new Date(at).toISOString() : null;
}
export function deploymentStatus(row, now = Date.now()) {
  const unknown = { status: "unknown", stale: true, online_sha: null, latest_sha: null, last_checked_at: null };
  if (!row || typeof row.message !== "string" || row.message.length > 10000) return unknown;
  let value; try { value = JSON.parse(row.message); } catch { return unknown; }
  if (value?.version !== 1 || value.repository !== "lesanderst2of-hash/x-" || !STATES.has(value.status)) return unknown;
  const result = { status: value.status };
  for (const key of ["online_sha", "latest_sha", "previous_sha"]) result[key] = typeof value[key] === "string" && SHA.test(value[key]) ? value[key] : null;
  for (const key of ["last_checked_at", "last_attempted_at", "last_deployed_at", "observed_at"]) result[key] = stamp(value[key]);
  result.last_error = ERRORS.has(value.last_error) ? value.last_error : null;
  result.rollback = ["not_needed", "succeeded", "failed"].includes(value.rollback) ? value.rollback : null;
  const received = stamp(row.created_at), checked = Date.parse(result.last_checked_at);
  result.stale = !received || !Number.isFinite(checked) || checked > now + 300000 || now - checked > 600000;
  result.received_at = received;
  return result;
}
