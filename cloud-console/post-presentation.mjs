/* Read-only display projection. Never derives publication success or usage rights. */
const TYPES = new Set(["ai_news", "hot_take", "tool_review", "project_intro", "life_discussion"]);
const REASONS = new Set(["authorized_attachment", "native_quote_preferred", "missing_authorization",
  "missing_hosted_asset", "media_disabled", "no_media", "media_constraints", "permission_expired"]);
const RIGHTS = new Set(["owned", "permission", "mixed", "unknown"]);
const RELEASES = new Set(["shipped", "preview", "roadmap"]);
const RELATIONSHIPS = new Set(["none_declared", "owned_project", "sponsored", "affiliate"]);
const PROJECT_REASONS = ["project_source_configuration", "project_bundle_path", "project_bundle_size",
  "project_bundle_unreadable", "project_bundle_unavailable", "project_bundle_schema",
  "project_fields_missing_or_unknown", "project_sensitive_text", "project_text_incomplete_or_oversize",
  "project_official_domain_mismatch", "project_dates_invalid", "project_evidence_expired",
  "project_snapshot_mismatch", "project_quote_not_in_snapshot", "project_release_status_missing",
  "project_relationship_missing", "project_duplicate_source", "cached_snapshot_unavailable",
  "project_source_withdrawn", "project_snapshot_unavailable", "project_snapshot_changed_or_expired"];
const boundedCount = value => Number.isSafeInteger(value) && value >= 0 && value <= 1000000 ? value : null;
const object = value => value && typeof value === "object" && !Array.isArray(value);
const timestamp = value => typeof value === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(value)
  && Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0, 19) === value.slice(0, 19) ? value : null;
const X_PATH = /^\/(?:[A-Za-z0-9_]{1,15}|[1-9][0-9]{15,24}|i\/web)\/status\/([1-9][0-9]{0,24})\/?$/;

function citedXIdentity(raw, safeURL) {
  // Match publication.py's status paths, including Buffer's numeric author
  // URLs. The caller still verifies the complete cited URL and pinned body.
  if (typeof raw !== "string" || raw.length > 4096 || /[\x00-\x20\x7f\\]/.test(raw)) return null;
  const safe = safeURL(raw);
  if (!safe) return null;
  const url = new URL(safe);
  if (url.protocol !== "https:" || url.username || url.password || url.port
      || !["x.com", "www.x.com", "twitter.com", "www.twitter.com"].includes(url.hostname)) return null;
  return X_PATH.exec(url.pathname)?.[1] || null;
}

function publication(evidence, body, safeURL) {
  const marker = evidence.publication;
  if (!object(marker) || marker.version !== 1 || typeof marker.text !== "string") return { form: "unknown" };
  if (marker.quote_id === null && marker.quote_url === null && marker.text === body) return { form: "text" };
  const url = safeURL(marker.quote_url);
  if (!url || typeof marker.quote_id !== "string" || !/^[1-9][0-9]{0,24}$/.test(marker.quote_id)) return { form: "unknown" };
  if (citedXIdentity(marker.quote_url, safeURL) !== marker.quote_id) return { form: "unknown" };
  const ids = new Set((Array.isArray(evidence.claims) ? evidence.claims.slice(0, 256) : [])
    .filter(object).map(item => item.source_id));
  const cited = (Array.isArray(evidence.news) ? evidence.news.slice(0, 256) : [])
    .some(item => object(item) && ids.has(item.id) && item.url === url);
  const lines = body.split(/(?<=\n)/), quoted = lines.filter(line => line.trim() === url);
  if (!cited || !quoted.length || lines.filter(line => line.trim() !== url).join("").replace(/[\r\n]+$/, "") !== marker.text
      || !marker.text.trim()) return { form: "unknown" };
  return { form: "native_quote", quote_url: url };
}

export function postPresentation(evidence, body, media, status, safeURL, clean) {
  const result = { version: 1, content_type: "unknown", intent: "unknown",
    delivery: "unknown", rights_status: "unknown", attachment_count: media.length };
  if (!object(evidence) || typeof body !== "string") return result;
  const category = evidence.content_category;
  if (object(category) && TYPES.has(category.content_type)
      && (category.version === 2 && category.label_basis === "editorial_category_v2"
        || category.version === 1 && category.label_basis === "editorial_category_v1"
          && category.content_type !== "project_intro")) result.content_type = category.content_type;
  let wire = publication(evidence, body, safeURL);
  result.intent = wire.form;
  if (wire.quote_url) result.quote_url = wire.quote_url;
  const selection = evidence.media_selection;
  const validSelection = object(selection) && selection.version === 1
    && ["attachment", "native_quote", "text"].includes(selection.format)
    && REASONS.has(selection.reason) && RIGHTS.has(selection.rights_status)
    && boundedCount(selection.media_count) !== null && selection.media_count <= 4;
  if (validSelection) {
    result.selection_reason = selection.reason;
    const bases = media.map(selected => {
      const registered = (Array.isArray(evidence.media) ? evidence.media.slice(0, 16) : [])
        .find(item => object(item) && item.url === selected.url && item.source_url === selected.source_url);
      const rights = registered?.rights;
      return object(rights) && rights.verified_by === "operator_config"
        && rights.scope === "x_attachment"
        && ["owned", "permission"].includes(rights.basis)
        && rights.source_url === selected.source_url && rights.media_url === selected.url
        && typeof rights.reference === "string" && rights.reference.trim()
        ? rights.basis : "unknown";
    });
    if (bases.length && !bases.includes("unknown"))
      result.rights_status = new Set(bases).size === 1 ? bases[0] : "mixed";
  }
  // A freshly audited ready row has no pinned wire receipt yet. Only show its
  // bounded planned form; never use this fallback for submitted/history rows.
  if (status === "ready" && !Object.hasOwn(evidence, "publication") && validSelection) {
    if (selection.format === "text" && selection.media_count === 0 && media.length === 0) wire = { form: "text" };
    else if (selection.format === "attachment" && selection.media_count === media.length && media.length > 0
        && ["owned", "permission", "mixed"].includes(result.rights_status)) {
      const intent = evidence.attachment_intent;
      const validIntent = !Object.hasOwn(evidence, "attachment_intent") || object(intent) && intent.version === 1
        && Object.keys(intent).length === 2 && Array.isArray(intent.asset_fingerprints)
        && intent.asset_fingerprints.length === media.length
        && intent.asset_fingerprints.every(value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value))
        && new Set(intent.asset_fingerprints).size === media.length;
      if (validIntent) wire = { form: "text" };
    } else if (selection.format === "native_quote" && selection.media_count === 0
        && !Object.hasOwn(evidence, "attachment_intent")) {
      for (const line of body.split(/\r?\n/)) {
        const url = safeURL(line.trim());
        if (!url) continue;
        const id = citedXIdentity(line.trim(), safeURL);
        if (!id) continue;
        const quote = publication({ ...evidence, publication: { version: 1, quote_id: id, quote_url: url,
          text: body.split(/(?<=\n)/).filter(value => value.trim() !== url).join("").replace(/[\r\n]+$/, "") } }, body, safeURL);
        if (quote.form === "native_quote") { wire = quote; break; }
      }
    }
    result.intent = wire.form;
    if (wire.quote_url) result.quote_url = wire.quote_url;
  }
  // The pinned wire format wins over media inventory or category.native_quote.
  // A native quote's source photo is never an independent attachment.
  if (wire.form === "native_quote") {
    result.attachment_count = 0;
    result.rights_status = "unknown";
  } else if (wire.form === "text" && media.length) {
    result.intent = media.some(item => ["video", "gif"].includes(item.type)) ? "video" : "image";
  }
  const delivery = evidence.media_delivery;
  if (status === "ready") {
    result.delivery = "not_submitted";
  } else if (object(delivery) && delivery.status === "text_fallback" && wire.form !== "native_quote") {
    result.delivery = "text_fallback";
  } else if (object(delivery) && delivery.status === "attached" && media.length && wire.form !== "native_quote") {
    result.delivery = "attached";
  }
  // Old records remain unknown; none of these labels proves visibility on X.
  result.project = { status: "not_recorded", sources: [] };
  const citedIds = new Set((Array.isArray(evidence.claims) ? evidence.claims.slice(0, 256) : [])
    .filter(object).map(item => item.source_id));
  for (const item of (Array.isArray(evidence.news) ? evidence.news.slice(0, 256) : [])) {
    if (!object(item) || !citedIds.has(item.id)) continue;
    const project = item.project_context;
    if (!object(project) || project.version !== 1
        || project.provenance !== "operator_reviewed_official_snapshot"
        || project.editorial_purpose !== "project_intro") continue;
    const url = safeURL(project.official_url);
    if (!url || item.url !== url || !RELEASES.has(project.release_status)
        || !RELATIONSHIPS.has(project.relationship) || typeof project.project_name !== "string"
        || !project.project_name.trim() || project.project_name.length > 200
        || !/^[a-f0-9]{64}$/.test(project.snapshot_sha256 || "")) continue;
    const summary = typeof item.summary === "string" ? item.summary : "";
    const quotes = {};
    for (const key of ["capability_quote", "limitation_quote"]) {
      const quote = project[key];
      if (typeof quote === "string" && quote.trim() && quote.length <= 1000 && summary.includes(quote))
        quotes[key] = clean(quote, 800) + (quote.length > 800 ? "…" : "");
    }
    if (result.project.sources.some(source => source.url === url)) continue;
    result.project.sources.push({ name: clean(project.project_name, 200), url,
      release_status: project.release_status, relationship: project.relationship,
      observed_at: timestamp(project.observed_at), ...quotes });
    if (result.project.sources.length === 4) break;
  }
  if (result.project.sources.length) result.project.status = "documented";
  return result;
}

export function projectSupplyStats(raw) {
  if (!object(raw)) return null;
  const result = {};
  for (const key of ["configured_sources", "eligible_candidates", "rank_input", "ranked", "eligible", "selected"]) {
    const value = boundedCount(raw[key]);
    if (value !== null) result[key] = value;
  }
  // Only fixed counter names may leave the server; no URLs, quotes or paths.
  for (const field of ["rejection_counts"]) {
    if (!object(raw[field])) continue;
    const values = {};
    for (const key of PROJECT_REASONS) {
      const value = boundedCount(raw[field][key]);
      if (value !== null) values[key] = value;
    }
    if (Object.keys(values).length) result[field] = values;
  }
  if (object(raw.source_counts) && Object.keys(raw.source_counts).length <= 20) {
    const sources = Object.values(raw.source_counts);
    const counts = {};
    for (const key of ["sampled_items", "valid_snapshots"]) {
      const known = sources.map(source => object(source) ? boundedCount(source[key]) : null).filter(value => value !== null);
      if (known.length === sources.length && known.length) {
        const total = known.reduce((sum, value) => sum + value, 0);
        if (boundedCount(total) !== null) counts[key] = total;
      }
    }
    if (Object.keys(counts).length) result.source_counts = counts;
  }
  return Object.keys(result).length ? result : null;
}

const GENERATION_COUNTS = ["ranked_topics", "drafts_returned", "drafts_accepted", "reviews_returned", "audit_approved"];
const GENERATION_STAGES = ["collect", "rank", "compose", "draft_check", "audit", "persist"];
const GENERATION_OUTCOMES = ["not_attempted", "generation_in_progress", "no_generation_capacity",
  "no_fresh_candidates", "no_eligible_topics", "no_drafts_returned", "draft_checks_rejected",
  "audit_rejected", "post_not_saved", "generated", "ai_budget_limited", "model_output_deferred",
  "generation_deferred", "configuration_or_credentials_rejected", "project_snapshot_invalidated",
  "x_snapshot_invalidated"];
const DRAFT_REJECTIONS = ["sensitive_content", "political_topic_excluded", "unverified_trend_claim",
  "links_mentions_or_empty", "no_evidence_claims", "invalid_source_or_quote", "unsupported_number",
  "too_many_sources_for_short_post", "overlength", "text_duplicate", "verbatim_source",
  "previously_covered_source", "content_type_mismatch", "native_quote_required",
  "unsupported_firsthand_experience", "invalid_or_duplicate_key", "other"];
const AUDIT_REJECTIONS = ["missing_or_duplicate_review", "unsupported_facts", "unsafe", "duplicate",
  "not_original", "not_relevant", "style_generic_stance_tail", "style_repeated_generic_frame",
  "invalid_style_review", "quality_below_threshold", "other"];
const GENERATION_ERRORS = ["network_timeout", "dns_failed", "tls_certificate", "tls_handshake",
  "connection_refused", "http_protocol", "network_unconfirmed", "proxy_unreachable",
  "proxy_tunnel_failed", "proxy_settings_invalid", "response_size_limit", "invalid_json",
  "non_public_dns", "dns_empty", "dns_result_limit", "rate_limited", "configuration_or_credentials_rejected",
  "provider_server_error", "http_rejected", "invalid_model_output", "budget_limited"];

function fixedCounts(raw, keys) {
  if (!object(raw)) return null;
  const result = {};
  for (const key of keys) {
    const value = boundedCount(raw[key]);
    if (value !== null) result[key] = value;
  }
  return Object.keys(result).length ? result : null;
}

export function generationStats(raw) {
  // Fixed codes and bounded counters only. No AI reason, source text, draft,
  // checkpoint payload, path, exception or arbitrary key leaves this projection.
  if (!object(raw)) return null;
  const result = fixedCounts(raw, GENERATION_COUNTS) || {};
  if (["zh-evidence-led-variety-5", "zh-evidence-led-variety-6"].includes(raw.writing_version))
    result.writing_version = raw.writing_version;
  if (GENERATION_STAGES.includes(raw.generation_stage)) result.generation_stage = raw.generation_stage;
  if (GENERATION_OUTCOMES.includes(raw.editorial_outcome)) result.editorial_outcome = raw.editorial_outcome;
  if (GENERATION_ERRORS.includes(raw.generation_error_code)) result.generation_error_code = raw.generation_error_code;
  if (["collected", "selected", "drafted"].includes(raw.resumed_content_stage)) result.resumed_content_stage = raw.resumed_content_stage;
  if (typeof raw.ai_budget_limited === "boolean") result.ai_budget_limited = raw.ai_budget_limited;
  if (typeof raw.generation_deferred === "boolean") result.generation_deferred = raw.generation_deferred;
  for (const [field, keys] of [["draft_rejection_reasons", DRAFT_REJECTIONS], ["audit_rejection_reasons", AUDIT_REJECTIONS]]) {
    const counts = fixedCounts(raw[field], keys);
    if (counts) result[field] = counts;
  }
  const structure = raw.writing_structure;
  if (object(structure) && [1, 2].includes(structure.version)) {
    const value = { version: structure.version, ...fixedCounts(structure,
      ["sample_count", "limit", "explicit_news_then_view_count", "report_then_stance_count", "detail_cued_stance_count", "choice_label_count"]) };
    for (const [field, keys] of [
      ["opening_counts", ["question", "announcement_cue", "other"]],
      ["ending_counts", ["question", "generic_conclusion_cue", "other"]],
      ["functional_shape_counts", ["list", "report_then_stance", "other"]],
      ["stance_tail_counts", ["judgment", "expectation", "question", "none"]],
      ["paragraph_counts", Array.from({ length: 101 }, (_, index) => String(index))],
    ]) {
      const counts = fixedCounts(structure[field], keys);
      if (counts) value[field] = counts;
    }
    result.writing_structure = value;
  }
  return Object.keys(result).length ? result : null;
}
