-- Private original-post workbench v1. No comment tables or production DDL.
-- Times are canonical UTC ISO strings, as in the existing publisher schema.
CREATE TABLE IF NOT EXISTS studio_briefs (
 id TEXT PRIMARY KEY, version INTEGER NOT NULL CHECK(version=1),
 source_job_id TEXT NOT NULL, policy_hash TEXT NOT NULL, source_digest TEXT NOT NULL,
 title TEXT NOT NULL, content_type TEXT NOT NULL, brief_json TEXT NOT NULL,
 created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
 UNIQUE(source_job_id,source_digest)
);
CREATE INDEX IF NOT EXISTS studio_briefs_expiry ON studio_briefs(expires_at,created_at);
CREATE TABLE IF NOT EXISTS studio_drafts (
 id TEXT PRIMARY KEY, brief_id TEXT NOT NULL UNIQUE REFERENCES studio_briefs(id),
 version INTEGER NOT NULL CHECK(version=1), current_revision INTEGER NOT NULL CHECK(current_revision>=1),
 status TEXT NOT NULL CHECK(status IN ('editing','queued','auditing','approved','rejected','expired','unknown')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, submitted_at TEXT, reviewed_at TEXT,
 approval_post_id TEXT, rejection_code TEXT, audit_usage_id TEXT
);
CREATE INDEX IF NOT EXISTS studio_drafts_queue ON studio_drafts(status,submitted_at,id);
CREATE TABLE IF NOT EXISTS studio_revisions (
 draft_id TEXT NOT NULL REFERENCES studio_drafts(id), version INTEGER NOT NULL CHECK(version>=1),
 body TEXT NOT NULL, claims_json TEXT NOT NULL, content_hash TEXT NOT NULL,
 producer TEXT NOT NULL CHECK(producer IN ('chatgpt','console')), created_at TEXT NOT NULL,
 PRIMARY KEY(draft_id,version)
);
CREATE INDEX IF NOT EXISTS studio_revisions_chat_save ON studio_revisions(created_at DESC) WHERE producer='chatgpt';
CREATE TABLE IF NOT EXISTS studio_operations (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('create','revise','submit','audit')),
 draft_id TEXT NOT NULL REFERENCES studio_drafts(id), request_hash TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('complete','running','unknown')),
 response_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS studio_operations_draft ON studio_operations(draft_id,created_at);
