/* Synthetic local visual review only. No production clients, credentials or writes. */
import http from "node:http";
import { readFile } from "node:fs/promises";
import { postPresentation } from "../cloud-console/post-presentation.mjs";

const assets = new URL("../cloud-console/assets/", import.meta.url);
const now = "2026-10-20T11:30:00Z", source = "https://example.org/project";
const safe = value => {
  try { const url = new URL(value); return url.protocol === "https:" && !url.username && !url.password ? url.href : null; }
  catch { return null; }
};
const project = { version: 1, provenance: "operator_reviewed_official_snapshot", editorial_purpose: "project_intro",
  project_name: "演示项目 · 本地笔记导出", official_url: source, observed_at: now,
  reviewed_at: now, snapshot_sha256: "a".repeat(64), release_status: "preview", relationship: "none_declared",
  capability_quote: "可以导出本地 Markdown 文件。", limitation_quote: "预览版暂不支持多人协作。" };
function post(id, topic, text, category, status, media = [], selection = null, quote = null) {
  const newsURL = quote || source, evidence = {
    claims: [{ source_id: "demo" }], news: [{ id: "demo", url: newsURL,
      summary: project.capability_quote + project.limitation_quote, ...(category === "project_intro" && !quote ? { project_context: project } : {}) }],
    publication: { version: 1, text: quote ? text.split("\n").filter(line => line !== quote).join("\n") : text,
      quote_id: quote ? quote.split("/").pop() : null, quote_url: quote },
    content_category: { version: 2, content_type: category, label_basis: "editorial_category_v2", native_quote: Boolean(quote) },
    media, ...(selection ? { media_selection: selection } : {}),
  };
  const presentation = postPresentation(evidence, text, media, status, safe, value => value);
  return { id, topic, text, status, quality_score: 91, value_score: 90, generated_at: now,
    expires_at: "2026-10-20T15:30:00Z", due_at: status === "queued" ? "2026-10-20T12:43:00Z" : null,
    media: media.map(({ type, url, source_url }) => ({ type, url, source_url })), presentation };
}
function posts(status) {
  const asset = "https://cdn.example.org/owned-screen.png", quote = "https://x.com/example/status/1234567890123456789";
  return [
    post("owned-project", "项目介绍 · 自有截图", "工具换了一轮又一轮，笔记至少得能带走。\n\n这个项目把本地导出放在显眼位置。对需要长期留档的人，这个细节比又多一个 AI 按钮实在。\n" + source, "project_intro", status,
      [{ type: "image", url: asset, source_url: source, rights: { verified_by: "operator_config", basis: "owned", scope: "x_attachment", reference: "synthetic fixture", media_url: asset, source_url: source } }],
      { version: 1, format: "attachment", reason: "authorized_attachment", rights_status: "owned", media_count: 1 }),
    post("quote", "热点观察 · 保留原帖视频", "这个演示最值得看的，其实是最后那个失败步骤。\n" + quote, "hot_take", status, [],
      { version: 1, format: "native_quote", reason: "native_quote_preferred", rights_status: "unknown", media_count: 0 }, quote),
    post("no-rights", "生活讨论 · 等待素材授权", "通知越来越聪明了，关通知的入口倒是越来越难找。\n" + source, "life_discussion", status, [],
      { version: 1, format: "text", reason: "missing_authorization", rights_status: "unknown", media_count: 0 }),
    { id: "legacy", topic: "历史记录 · 缺少类型信息", text: "旧记录保留原貌，缺失的分类和媒体结果不推测。", status,
      quality_score: 90, generated_at: now },
  ];
}
const files = { "/": "index.html", "/index.html": "index.html", "/style.css": "style.css", "/app.js": "app.js", "/owned-media-template.json": "owned-media-template.json" };
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  res.setHeader("Cache-Control", "no-store"); res.setHeader("Referrer-Policy", "no-referrer");
  if (req.method !== "GET") { res.writeHead(405); res.end("Synthetic read-only preview"); return; }
  let data;
  if (url.pathname === "/api/session") data = { authenticated: true, identity: { email: "offline-demo@example.org" }, csrf_token: "synthetic-local-preview" };
  else if (url.pathname === "/api/overview") data = { control: { paused: true, reason: "synthetic", updated_at: now },
    timezone: "Asia/Shanghai", observed_at: now, counts: { ready: 4, queued: 0, published: 0, uncertain: 0, sending: 0 },
    usage: { day: { effective_usd: 0, calls: 0, unconfirmed: 0 }, month: { effective_usd: 0, calls: 0, unconfirmed: 0 } }, schedule: null };
  else if (url.pathname === "/api/posts") data = { status: url.searchParams.get("status") || "ready", posts: posts(url.searchParams.get("status") || "ready") };
  else if (url.pathname === "/api/runs") data = { runs: [{ id: "demo", status: "complete", started_at: now, finished_at: now,
    stats: { generated: 2, submitted: 0, project_supply: { configured_sources: 2, eligible_candidates: 5, rank_input: 4, ranked: 4, eligible: 2, selected: 1, rejection_counts: { project_evidence_expired: 2 } } } }] };
  else if (url.pathname === "/api/deployment") data = { deployment: { status: "unknown", stale: true } };
  else if (url.pathname === "/api/trends") data = { result: { status: "not_sampled", records: [] } };
  if (data) { res.setHeader("Content-Type", "application/json"); res.end(JSON.stringify(data)); return; }
  const name = files[url.pathname];
  if (!name) { res.writeHead(404); res.end(); return; }
  let body = await readFile(new URL(name, assets), "utf8");
  if (name.endsWith(".html")) body = body.replace('<main id="main-content" tabindex="-1">', '<main id="main-content" tabindex="-1"><p class="notice">离线设计预览 · 全部为合成数据和示例文案，不代表真实帖子或已上线功能。</p>');
  if (name === "app.js") body = body.replaceAll("生产数据库", "离线示例数据").replaceAll("已读取云端", "已读取离线示例").replaceAll("读取当前页面的云端记录", "读取当前页面的合成测试数据").replaceAll("生产记录", "合成示例记录");
  res.setHeader("Content-Type", name.endsWith(".html") ? "text/html; charset=utf-8" : name.endsWith(".js") ? "text/javascript; charset=utf-8" : name.endsWith(".json") ? "application/json" : "text/css; charset=utf-8");
  res.end(body);
});
server.listen(8794, "127.0.0.1", () => console.log("Synthetic read-only preview: http://127.0.0.1:8794/#posts"));
for (const signal of ["SIGTERM", "SIGINT"]) process.on(signal, () => server.close(() => process.exit(0)));
