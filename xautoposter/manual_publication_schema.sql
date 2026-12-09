-- Explicit optional installation, never executed on worker startup.
CREATE TABLE IF NOT EXISTS studio_publications (
 id TEXT PRIMARY KEY, draft_id TEXT NOT NULL REFERENCES studio_drafts(id),
 revision INTEGER NOT NULL CHECK(revision>=1), request_hash TEXT NOT NULL,
 preview_hash TEXT NOT NULL, payload_json TEXT NOT NULL, owner_sub TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('requested','ready','rejected','expired','unknown')),
 created_at TEXT NOT NULL, expires_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 result_json TEXT NOT NULL, UNIQUE(draft_id,revision)
);
CREATE INDEX IF NOT EXISTS studio_publications_pending ON studio_publications(status,created_at);
