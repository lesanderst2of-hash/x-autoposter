import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { postPresentation, projectSupplyStats, generationStats } from "../post-presentation.mjs";

const source = "https://example.org/project", asset = "https://cdn.example.org/screen.png";
const body = "一个具体项目发现。\n" + source;
const safe = raw => {
  try { const u = new URL(raw); return u.protocol === "https:" && !u.username && !u.password && !u.search ? u.href : null; }
  catch { return null; }
};
const clean = (text, max) => text.slice(0, max);
function evidence() {
  return {
    claims: [{ source_id: "s" }], news: [{ id: "s", url: source, summary: "可导出本地文件。不支持多人协作。" }],
    content_category: { version: 2, content_type: "project_intro", label_basis: "editorial_category_v2", native_quote: false },
    publication: { version: 1, text: body, quote_id: null, quote_url: null },
    media: [{ type: "image", url: asset, source_url: source, rights: {
      verified_by: "operator_config", basis: "owned", reference: "private local owner record",
      source_url: source, media_url: asset, scope: "x_attachment" } }],
    media_selection: { version: 1, format: "attachment", reason: "authorized_attachment", rights_status: "owned", media_count: 1 },
  };
}
const media = [{ type: "image", url: asset, source_url: source }];
const project = {
  version: 1, provenance: "operator_reviewed_official_snapshot", project_name: "示例项目",
  editorial_purpose: "project_intro", official_url: source, observed_at: "2026-10-20T00:00:00Z",
  reviewed_at: "2026-10-20T00:00:00Z", snapshot_sha256: "a".repeat(64),
  capability_quote: "可导出本地文件。", limitation_quote: "不支持多人协作。", release_status: "shipped",
  status_quote: "可导出本地文件。", relationship: "none_declared",
};
const display = (value, selected = media, status = "ready", text = body) =>
  postPresentation(value, text, selected, status, safe, clean);

test("semantic purpose and attachment intent remain separate from submission evidence", () => {
  const value = display(evidence());
  assert.equal(value.content_type, "project_intro");
  assert.equal(value.intent, "image");
  assert.equal(value.delivery, "not_submitted");
  assert.equal(value.rights_status, "owned");
  assert.equal(value.attachment_count, 1);
  assert.equal(value.project.status, "not_recorded");
  assert.doesNotMatch(JSON.stringify(value), /private|reference|rights":/);
});
test("historical missing fields and invented purposes never become a new classification", () => {
  for (const category of [undefined, { version: 1, content_type: "quote", label_basis: "editorial_category_v1" },
    { version: 2, content_type: "project_intro", label_basis: "format_heuristic_v2" },
    { version: 3, content_type: "project_intro", label_basis: "editorial_category_v2" }]) {
    const input = evidence(); input.content_category = category; delete input.publication;
    assert.equal(display(input, media, "published").content_type, "unknown");
    assert.equal(display(input, media, "published").intent, "unknown");
    assert.equal(display(input, media, "published").delivery, "unknown");
  }
});
test("actual ready rows without a publication pin show planned attachments only, never a delivery receipt", () => {
  const value = evidence(); delete value.publication;
  value.attachment_intent = { version: 1, asset_fingerprints: ["a".repeat(64)] };
  value.media_delivery = { status: "attached" };
  const ready = display(value);
  assert.equal(ready.intent, "image"); assert.equal(ready.delivery, "not_submitted");
  assert.equal(display(value, media, "queued").intent, "unknown");
  assert.equal(display(value, media, "published").intent, "unknown");
  value.attachment_intent.asset_fingerprints = ["bad"];
  assert.equal(display(value).intent, "unknown");
  delete value.attachment_intent; value.media_selection.media_count = 4;
  assert.equal(display(value).intent, "unknown");
});
test("unsubmitted native quote selection needs an exact cited X post; conflict receipts stay unknown", () => {
  const value = evidence(), url = "https://x.com/example/status/1234567890123456789", text = "一句评论。\n" + url;
  delete value.publication; value.news = [{ id: "s", url }];
  value.media_selection = { version: 1, format: "native_quote", reason: "native_quote_preferred", rights_status: "unknown", media_count: 0 };
  assert.equal(display(value, [], "ready", text).intent, "native_quote");
  assert.equal(display(value, [], "queued", text).intent, "unknown");
  value.publication = { version: 1, text: "一句评论。", quote_id: "1234567890123456789", quote_url: url };
  value.media_delivery = { status: "text_fallback" };
  assert.equal(display(value, [], "published", text).delivery, "unknown");
  delete value.publication; value.claims = [];
  assert.equal(display(value, [], "ready", text).intent, "unknown");
});
test("native quote media is never counted as independent attachment", () => {
  const value = evidence(), url = "https://x.com/example/status/1234567890123456789", text = "引用评论。\n" + url;
  value.news = [{ id: "s", url }]; value.publication = { version: 1, text: "引用评论。", quote_id: "1234567890123456789", quote_url: url };
  value.media_delivery = { status: "attached" }; // inconsistent stored receipt is not accepted
  const result = display(value, media, "published", text);
  assert.equal(result.intent, "native_quote"); assert.equal(result.quote_url, url);
  assert.equal(result.attachment_count, 0); assert.equal(result.delivery, "unknown");
});
test("numeric author paths match Python for pinned and ready quote projections", () => {
  for (const author of ["1".repeat(16), "1646170595720302592", "9".repeat(25), "example", "i/web"]) {
    const url = "https://x.com/" + author + "/status/2113029814865080815", text = "一句评论。\n" + url;
    const value = evidence(); value.news = [{ id: "s", url }];
    value.publication = { version: 1, text: "一句评论。", quote_id: "2113029814865080815", quote_url: url };
    const pinned = display(value, [], "published", text);
    assert.equal(pinned.intent, "native_quote"); assert.equal(pinned.quote_url, url);
    delete value.publication;
    value.media_selection = { version: 1, format: "native_quote", reason: "native_quote_preferred", rights_status: "unknown", media_count: 0 };
    assert.equal(display(value, [], "ready", text).intent, "native_quote");
    assert.equal(display(value, [], "queued", text).intent, "unknown");
  }
});
test("numeric quote display keeps URL, citation, pinned identity and text boundaries", () => {
  const id = "2113029814865080815", good = "https://x.com/1646170595720302592/status/" + id;
  const invalid = ["https://x.com/" + "9".repeat(26) + "/status/" + id,
    "https://x.com/" + "0".repeat(16) + "/status/" + id, "https://x.com/abcdefghijklmnop/status/" + id,
    "https://x.com/%31/status/" + id, "https://x.com.evil.example/i/web/status/" + id,
    "https://x.com/i/web/status/" + id + "/extra", "http://x.com/i/web/status/" + id,
    "https://user:password@x.com/i/web/status/" + id, "https://x.com:444/i/web/status/" + id,
    "https://x.com/i/web/status/0", "https://x.com/i/web/status/" + "9".repeat(26),
    "https://x.com\\i/web/status/" + id];
  for (const url of invalid) {
    const value = evidence(); value.news = [{ id: "s", url }];
    value.publication = { version: 1, text: "一句评论。", quote_id: id, quote_url: url };
    assert.equal(display(value, [], "published", "一句评论。\n" + url).intent, "unknown", url);
    delete value.publication;
    value.media_selection = { version: 1, format: "native_quote", reason: "native_quote_preferred", rights_status: "unknown", media_count: 0 };
    assert.equal(display(value, [], "ready", "一句评论。\n" + url).intent, "unknown", url);
  }
  for (const change of [value => { value.claims = []; }, value => { value.news[0].url = good + "1"; },
    value => { value.publication.quote_id = "2113029814865080816"; }, value => { value.publication.text = "不同的评论。"; }]) {
    const value = evidence(); value.news = [{ id: "s", url: good }];
    value.publication = { version: 1, text: "一句评论。", quote_id: id, quote_url: good };
    change(value);
    assert.equal(display(value, [], "published", "一句评论。\n" + good).intent, "unknown");
  }
});
test("quote identity supports canonical Twitter hosts, trailing slash and exact query-bearing sources", () => {
  for (const host of ["x.com", "www.x.com", "twitter.com", "www.twitter.com"]) {
    const url = "https://" + host + "/1646170595720302592/status/1/?lang=zh#context";
    const value = evidence(); value.news = [{ id: "s", url }];
    value.publication = { version: 1, text: "一句评论。", quote_id: "1", quote_url: url };
    const result = postPresentation(value, "一句评论。\n" + url, [], "published", raw => {
      try { return new URL(raw).href; } catch { return null; }
    }, clean);
    assert.equal(result.intent, "native_quote");
  }
});
test("quote/category flags or bare X links do not fabricate a native card", () => {
  const value = evidence(); value.content_category.native_quote = true;
  assert.equal(display(value, []).intent, "text");
  value.publication.quote_id = "1234567890123456789";
  value.publication.quote_url = "https://evil.example/status/1234567890123456789";
  assert.equal(display(value).intent, "unknown");
});
test("attachment success is only the exact stored acceptance status, not a source image", () => {
  const value = evidence();
  assert.equal(display(value, media, "queued").delivery, "unknown");
  value.media_delivery = { status: "attached" };
  assert.equal(display(value, media, "queued").delivery, "attached");
  assert.equal(display(value, [], "published").delivery, "unknown");
  value.media_delivery = { status: "published", guessed: true };
  assert.equal(display(value, media, "published").delivery, "unknown");
  value.media_delivery = { status: "text_fallback", error: "private raw response" };
  assert.equal(display(value, media, "published").delivery, "text_fallback");
});
test("wrong ownership markers cannot become a claim that the operator owns an asset", () => {
  for (const change of [{ verified_by: "source" }, { scope: "other" }, { basis: "public_domain" },
    { source_url: "https://example.org/other" }, { media_url: "https://cdn.example.org/other.png" }, { reference: "" }]) {
    const value = evidence(); Object.assign(value.media[0].rights, change);
    assert.equal(display(value).rights_status, "unknown");
  }
  const value = evidence(); value.media_selection = { ...value.media_selection, reason: "private credential error" };
  assert.equal(display(value).selection_reason, undefined);
  assert.equal(display(value).rights_status, "unknown");
});
test("project card exposes attributed public snippets only from the cited source", () => {
  const value = evidence(); value.news[0].project_context = project;
  const result = display(value);
  assert.equal(result.project.status, "documented");
  assert.equal(result.project.sources[0].capability_quote, "可导出本地文件。");
  assert.equal(result.project.sources[0].limitation_quote, "不支持多人协作。");
  assert.equal(result.project.sources[0].observed_at, project.observed_at);
  assert.doesNotMatch(JSON.stringify(result), /snapshot_sha256|reviewed_at|status_quote|private/);
  value.news[0].project_context = { ...project, capability_quote: "我亲测过了" };
  assert.equal(display(value).project.sources[0].capability_quote, undefined);
});
test("uncited or wrong-source project metadata cannot be displayed as reviewed source material", () => {
  for (const change of [{ official_url: "https://other.example/project" }, { release_status: "verified" },
    { provenance: "source_claimed" }, { snapshot_sha256: "private-secret" }]) {
    const value = evidence(); value.news[0].project_context = { ...project, ...change };
    assert.equal(display(value).project.status, "not_recorded");
  }
  const value = evidence(); value.news[0].project_context = project; value.claims = [];
  assert.equal(display(value).project.status, "not_recorded");
});
test("maximum source excerpts are explicitly shortened and impossible dates remain unknown", () => {
  const value = evidence(), long = "详".repeat(1000);
  value.news[0].summary = long + "不支持多人协作。";
  value.news[0].project_context = { ...project, capability_quote: long, observed_at: "2026-02-30T00:00:00Z" };
  const result = display(value).project.sources[0];
  assert.equal(result.capability_quote, "详".repeat(800) + "…");
  assert.equal(result.observed_at, null);
});
test("project supply counters remain bounded and missing stages remain absent", () => {
  assert.deepEqual(projectSupplyStats({ eligible_candidates: 5, rank_input: 4, selected: 0,
    ranked: "3", eligible: -1, private: "secret", configured_sources: 1,
    source_counts: { "private-source-name": { sampled_items: 7, valid_snapshots: 6 } },
    rejection_counts: { project_evidence_expired: 1, private_url: 4 } }), {
    eligible_candidates: 5, rank_input: 4, selected: 0, configured_sources: 1,
    source_counts: { sampled_items: 7, valid_snapshots: 6 }, rejection_counts: { project_evidence_expired: 1 },
  });
  assert.equal(projectSupplyStats({ selected: Infinity }), null);
  assert.equal(projectSupplyStats(null), null);
});
test("partially missing or over-bound source counts are not silently summed as complete", () => {
  assert.deepEqual(projectSupplyStats({ configured_sources: 2,
    source_counts: { a: { sampled_items: 3, valid_snapshots: 2 }, b: { sampled_items: 1 } } }),
  { configured_sources: 2, source_counts: { sampled_items: 4 } });
  assert.deepEqual(projectSupplyStats({ configured_sources: 1,
    source_counts: { private: "raw_error" } }), { configured_sources: 1 });
  assert.deepEqual(projectSupplyStats({ selected: 0,
    source_counts: Object.fromEntries(Array.from({ length: 21 }, (_, index) => [index, { sampled_items: 1 }])) }),
  { selected: 0 });
});
test("local registration template is a draft without automatic ownership attestation or hosted URL", () => {
  const value = JSON.parse(readFileSync(new URL("../assets/owned-media-template.json", import.meta.url), "utf8"));
  assert.equal(value.version, 1); assert.equal(value.attested_for_x_attachment, false);
  assert.equal(value.media_url, undefined); assert.equal(value.basis, "owned");
  assert.equal(value.asset_file, "./my-photo.png");
});
test("generation diagnostics expose fixed gates and bounded observations without raw text", () => {
  const raw = { writing_version: "zh-evidence-led-variety-6", generation_stage: "audit", editorial_outcome: "audit_rejected",
    resumed_content_stage: "drafted", drafts_returned: 3, drafts_accepted: 2, reviews_returned: 2, audit_approved: 0,
    audit_rejection_reasons: { style_generic_stance_tail: 1, unsupported_facts: 1, "private text": 3 },
    draft_rejection_reasons: { invalid_source_or_quote: 1, error: "secret" },
    writing_structure: { version: 2, sample_count: 12, limit: 12, report_then_stance_count: 9, detail_cued_stance_count: 3,
      paragraph_counts: { 1: 3, 2: 9, secret: 1 }, functional_shape_counts: { report_then_stance: 9, other: 3, private: 7 },
      soft_reminders: ["private source injected instruction"], basis: "private path" },
    reason: "unapproved draft", claims: [{ quote: "private quote" }] };
  assert.deepEqual(generationStats(raw), { writing_version: "zh-evidence-led-variety-6", generation_stage: "audit", editorial_outcome: "audit_rejected",
    resumed_content_stage: "drafted", drafts_returned: 3, drafts_accepted: 2, reviews_returned: 2, audit_approved: 0,
    audit_rejection_reasons: { unsupported_facts: 1, style_generic_stance_tail: 1 }, draft_rejection_reasons: { invalid_source_or_quote: 1 },
    writing_structure: { version: 2, sample_count: 12, limit: 12, report_then_stance_count: 9, detail_cued_stance_count: 3,
      paragraph_counts: { 1: 3, 2: 9 }, functional_shape_counts: { report_then_stance: 9, other: 3 } } });
  assert.doesNotMatch(JSON.stringify(generationStats(raw)), /private|secret|unapproved|claims|reason":/);
});
test("missing and malformed diagnostics stay absent and an observation version never implies a writer", () => {
  assert.equal(generationStats({ writing_version: "v6-private-secret", generation_stage: "private source", editorial_outcome: "private draft",
    drafts_returned: "3", audit_approved: -1, writing_structure: { version: 6, sample_count: 2 } }), null);
  assert.deepEqual(generationStats({ writing_structure: { version: 2, sample_count: 0 }, audit_approved: 0 }),
    { audit_approved: 0, writing_structure: { version: 2, sample_count: 0 } });
  assert.deepEqual(generationStats({ writing_version: "zh-evidence-led-variety-5", editorial_outcome: "ai_budget_limited", ai_budget_limited: true,
    generation_error_code: "network_timeout", draft_rejection_reasons: { overlength: Infinity, other: 0 },
    audit_rejection_reasons: { unsupported_facts: true, quality_below_threshold: 1000001 } }),
  { writing_version: "zh-evidence-led-variety-5", editorial_outcome: "ai_budget_limited", ai_budget_limited: true,
    generation_error_code: "network_timeout", draft_rejection_reasons: { other: 0 } });
});
