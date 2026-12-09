-- REVIEWED INSTALL CANDIDATE ONLY. Do not run at application startup.
-- Requires a separately approved production DDL and role-membership change.
BEGIN;
SELECT pg_advisory_xact_lock(739102458);
DO $role$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='xstudio_publication_requester') THEN
  CREATE ROLE xstudio_publication_requester NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
 ELSE
  RAISE EXCEPTION 'Existing publication role requires reviewed recovery, not blind reinstall';
 END IF;
END $role$;
REVOKE ALL ON SCHEMA xstudio FROM PUBLIC;
GRANT USAGE ON SCHEMA xstudio TO xstudio_publication_requester;
SET LOCAL search_path TO xstudio,pg_catalog;
DO $new_table$ BEGIN
 IF to_regclass('xstudio.studio_publications') IS NOT NULL THEN
  RAISE EXCEPTION 'Existing publication table requires reviewed recovery';
 END IF;
END $new_table$;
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

REVOKE ALL ON studio_publications FROM PUBLIC;
GRANT SELECT ON studio_drafts TO xstudio_publication_requester;
GRANT SELECT,INSERT ON studio_publications TO xstudio_publication_requester;
GRANT SELECT,UPDATE(status,result_json,updated_at) ON studio_publications TO xstudio_reviewer;
GRANT SELECT ON studio_publications TO xstudio_reader,xstudio_editor;
CREATE POLICY studio_drafts_publication_read ON studio_drafts FOR SELECT TO xstudio_publication_requester USING(true);
ALTER TABLE studio_publications ENABLE ROW LEVEL SECURITY;
ALTER TABLE studio_publications FORCE ROW LEVEL SECURITY;
CREATE POLICY studio_publications_read ON studio_publications FOR SELECT TO xstudio_reader,xstudio_editor,xstudio_reviewer,xstudio_publication_requester USING(true);
CREATE POLICY studio_publications_request ON studio_publications FOR INSERT TO xstudio_publication_requester WITH CHECK(status='requested' AND result_json='{}');
CREATE POLICY studio_publications_process ON studio_publications FOR UPDATE TO xstudio_reviewer USING(status IN ('requested','ready')) WITH CHECK(status IN ('ready','rejected','expired','unknown'));
-- Original automated rows retain non-null model scores; manual rows must have no model scores.
ALTER TABLE xautoposter.posts ADD COLUMN IF NOT EXISTS review_mode TEXT NOT NULL DEFAULT 'model' CHECK(review_mode IN ('model','owner_manual'));
ALTER TABLE xautoposter.posts ALTER COLUMN quality_score DROP NOT NULL;
ALTER TABLE xautoposter.posts ALTER COLUMN value_score DROP NOT NULL;
-- Recreate this one reviewed check atomically; never trust a same-named check
-- with a different expression. The transaction rolls back on invalid old data.
ALTER TABLE xautoposter.posts DROP CONSTRAINT IF EXISTS posts_review_authority;
ALTER TABLE xautoposter.posts ADD CONSTRAINT posts_review_authority CHECK(
 (review_mode='model' AND quality_score IS NOT NULL AND value_score IS NOT NULL)
 OR (review_mode='owner_manual' AND quality_score IS NULL AND value_score IS NULL));
-- No membership grants here. The dedicated MCP login needs explicit requester membership approval.
-- No Buffer credentials, UPDATE/DELETE to requester, PUBLIC grants or SECURITY DEFINER functions.
COMMIT;
