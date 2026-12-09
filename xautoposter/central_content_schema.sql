-- Additive content metadata. Drafts and publication intents reuse xstudio and posts.
CREATE TABLE IF NOT EXISTS central_sources (
 id TEXT PRIMARY KEY, platform TEXT NOT NULL, external_id TEXT NOT NULL,
 current_revision INTEGER NOT NULL, content_hash TEXT NOT NULL,
 first_seen_at TEXT NOT NULL, observed_at TEXT NOT NULL, status TEXT NOT NULL,
 UNIQUE(platform,external_id)
);
CREATE TABLE IF NOT EXISTS central_source_revisions (
 source_id TEXT NOT NULL REFERENCES central_sources(id), revision INTEGER NOT NULL,
 content_hash TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(source_id,revision)
);
CREATE TABLE IF NOT EXISTS central_metric_snapshots (
 source_id TEXT NOT NULL REFERENCES central_sources(id), observed_at TEXT NOT NULL,
 metrics_json TEXT NOT NULL, PRIMARY KEY(source_id,observed_at)
);
CREATE TABLE IF NOT EXISTS central_collection_cursors (
 scope TEXT PRIMARY KEY, version INTEGER NOT NULL, cursor_json TEXT NOT NULL,
 updated_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS central_topics (
 id TEXT PRIMARY KEY, revision INTEGER NOT NULL, label TEXT NOT NULL,
 status TEXT NOT NULL, payload_json TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS central_evidence (
 id TEXT PRIMARY KEY, topic_id TEXT NOT NULL REFERENCES central_topics(id),
 topic_revision INTEGER NOT NULL, content_hash TEXT NOT NULL UNIQUE,
 payload_json TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS central_draft_meta (
 draft_id TEXT PRIMARY KEY, evidence_id TEXT NOT NULL REFERENCES central_evidence(id),
 revision INTEGER NOT NULL, payload_json TEXT NOT NULL, config_hash TEXT NOT NULL,
 approval_json TEXT, frozen INTEGER NOT NULL DEFAULT 0 CHECK(frozen IN (0,1))
);
CREATE TABLE IF NOT EXISTS central_content_audits (
 id TEXT PRIMARY KEY NOT NULL, ordinal INTEGER NOT NULL CHECK(ordinal>=1),
 draft_id TEXT NOT NULL, revision INTEGER NOT NULL, content_hash TEXT NOT NULL,
 policy_hash TEXT NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(draft_id,revision,policy_hash,ordinal)
);
CREATE INDEX IF NOT EXISTS central_sources_seen ON central_sources(platform,observed_at,id);
CREATE INDEX IF NOT EXISTS central_evidence_expiry ON central_evidence(expires_at,id);
CREATE TABLE IF NOT EXISTS central_assets (
 id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, payload_json TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS central_asset_refs (
 asset_id TEXT NOT NULL REFERENCES central_assets(id), draft_id TEXT NOT NULL,
 revision INTEGER NOT NULL, PRIMARY KEY(asset_id,draft_id,revision)
);
CREATE TABLE IF NOT EXISTS central_topic_rules (
 source_id TEXT PRIMARY KEY REFERENCES central_sources(id), group_key TEXT NOT NULL,
 group_label TEXT NOT NULL DEFAULT '', operation_task_id TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS central_discovery_hints (
 id TEXT PRIMARY KEY, platform TEXT NOT NULL, payload_json TEXT NOT NULL, observed_at TEXT NOT NULL
);
-- GitHub postbox: immutable content revisions and retained import/cleanup receipts.
CREATE TABLE IF NOT EXISTS central_postbox_items (
 post_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=1),
 status TEXT NOT NULL CHECK(status IN ('pending','accepted','rejected')),
 source_commit TEXT NOT NULL, source_tree TEXT NOT NULL, source_path TEXT NOT NULL,
 manifest_blob TEXT NOT NULL, body_blob TEXT NOT NULL, content_hash TEXT NOT NULL,
 text TEXT NOT NULL, manifest_json TEXT NOT NULL, files_json TEXT NOT NULL, images_json TEXT NOT NULL,
 created_at TEXT NOT NULL, imported_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 accepted_json TEXT, core_post_id TEXT UNIQUE, rejection_code TEXT,
 hosting_state TEXT NOT NULL DEFAULT 'local' CHECK(hosting_state IN ('local','running','verified','uncertain','failed')),
 hosted_json TEXT, hosting_error TEXT,
 PRIMARY KEY(post_id,revision)
);
CREATE TABLE IF NOT EXISTS central_postbox_sync (
 id TEXT PRIMARY KEY, source_commit TEXT, source_tree TEXT,
 status TEXT NOT NULL CHECK(status IN ('running','succeeded','failed')),
 imported_count INTEGER NOT NULL DEFAULT 0 CHECK(imported_count>=0),
 error_code TEXT, created_at TEXT NOT NULL, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS central_postbox_cleanup (
 id TEXT PRIMARY KEY, post_id TEXT NOT NULL, revision INTEGER NOT NULL,
 attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt>=1),
 expected_commit TEXT NOT NULL, paths_json TEXT NOT NULL, publication_json TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('pending','succeeded','uncertain','conflict','unavailable')),
 new_commit TEXT, error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 FOREIGN KEY(post_id,revision) REFERENCES central_postbox_items(post_id,revision)
);
CREATE INDEX IF NOT EXISTS central_postbox_status ON central_postbox_items(status,updated_at,post_id);
CREATE UNIQUE INDEX IF NOT EXISTS central_postbox_cleanup_attempt ON central_postbox_cleanup(post_id,revision,attempt);
