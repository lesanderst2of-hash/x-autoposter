-- Execute as database owner; private schema, session pooler 5432.
BEGIN;
CREATE SCHEMA IF NOT EXISTS xautoposter;
SET search_path TO xautoposter;
-- Portable logical schema. All times are canonical UTC ISO-8601 strings.
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
INSERT INTO schema_version(version) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS control (
  id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL CHECK(paused IN (0,1)),
  reason TEXT NOT NULL, updated_at TEXT NOT NULL
);
INSERT INTO control VALUES(1,1,'Initial setup: enable only after preflight','1970-01-01T00:00:00+00:00') ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS news (
  id TEXT PRIMARY KEY, source_id TEXT NOT NULL, url TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL, summary TEXT NOT NULL, published_at TEXT NOT NULL,
  trust DOUBLE PRECISION NOT NULL, primary_source INTEGER NOT NULL, publisher TEXT NOT NULL,
  title_hash TEXT NOT NULL, fetched_at TEXT NOT NULL, evaluated_at TEXT, used INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS news_fresh ON news(published_at, evaluated_at);
CREATE INDEX IF NOT EXISTS news_title_hash ON news(title_hash);
-- Additive v1 -> v2 migration; original history and pause flag are preserved.
CREATE TABLE IF NOT EXISTS content_jobs (
  id TEXT PRIMARY KEY, config_hash TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('collected','selected','drafted','complete','discarded')),
  failures INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL, expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS content_jobs_pending ON content_jobs(status, created_at);
CREATE TABLE IF NOT EXISTS topics (
  id TEXT PRIMARY KEY, label TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
  id TEXT PRIMARY KEY, topic_id TEXT NOT NULL UNIQUE REFERENCES topics(id),
  text TEXT NOT NULL, text_hash TEXT NOT NULL UNIQUE, evidence_json TEXT NOT NULL,
  quality_score DOUBLE PRECISION, value_score DOUBLE PRECISION,
  review_mode TEXT NOT NULL DEFAULT 'model' CHECK(review_mode IN ('model','owner_manual','github_postbox')),
  generated_at TEXT NOT NULL, expires_at TEXT NOT NULL, due_at TEXT,
  buffer_id TEXT UNIQUE, status TEXT NOT NULL CHECK(status IN ('ready','sending','uncertain','queued','published','rejected','expired','failed','cancelled')),
  submitted_at TEXT, published_at TEXT, error TEXT, run_id TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CONSTRAINT posts_review_authority CHECK ((review_mode='model' AND quality_score IS NOT NULL AND value_score IS NOT NULL)
      OR (review_mode IN ('owner_manual','github_postbox') AND quality_score IS NULL AND value_score IS NULL))
);
CREATE INDEX IF NOT EXISTS posts_status ON posts(status, generated_at);
CREATE INDEX IF NOT EXISTS posts_due ON posts(due_at);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, bucket TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
  started_at TEXT NOT NULL, finished_at TEXT, stats_json TEXT NOT NULL DEFAULT '{}', error TEXT
);
CREATE TABLE IF NOT EXISTS api_usage (
  id TEXT PRIMARY KEY, provider TEXT NOT NULL, stage TEXT NOT NULL, model TEXT NOT NULL,
  created_at TEXT NOT NULL, effective_usd DOUBLE PRECISION NOT NULL,
  input_tokens INTEGER, output_tokens INTEGER, result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_provider_date ON api_usage(provider,created_at);
CREATE TABLE IF NOT EXISTS cooldowns (
  provider TEXT PRIMARY KEY, until_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, created_at TEXT NOT NULL, severity TEXT NOT NULL,
  event_type TEXT NOT NULL, message TEXT NOT NULL
);
DROP VIEW IF EXISTS daily_counts;
CREATE OR REPLACE VIEW daily_counts AS
SELECT substr(CASE WHEN status='published' THEN COALESCE(published_at,due_at) ELSE due_at END,1,10) AS utc_date,
 SUM(CASE WHEN status='published' THEN 1 ELSE 0 END) AS published,
 SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END) AS queued,
 SUM(CASE WHEN status IN ('sending','uncertain') THEN 1 ELSE 0 END) AS uncertain
FROM posts WHERE due_at IS NOT NULL OR published_at IS NOT NULL
GROUP BY substr(CASE WHEN status='published' THEN COALESCE(published_at,due_at) ELSE due_at END,1,10);
INSERT INTO schema_version(version) VALUES(2) ON CONFLICT DO NOTHING;

REVOKE ALL ON SCHEMA xautoposter FROM PUBLIC, anon, authenticated;
REVOKE ALL ON ALL TABLES IN SCHEMA xautoposter FROM PUBLIC, anon, authenticated;
-- Provision a dedicated LOGIN role via the dashboard/admin session, with a generated
-- password (never in this file), and grant USAGE on this schema plus SELECT/INSERT/
-- UPDATE/DELETE on its tables. Use that role's SESSION pooler connection in Secrets.

COMMIT;
