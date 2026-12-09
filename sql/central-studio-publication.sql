-- Explicit reviewed upgrade. Never run on startup. No role memberships or
-- publishing switches are changed. Install after central control/content/postbox.
-- This replaces the older manual-publication installer for existing postbox hosts.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
DO $preflight$ BEGIN
 IF to_regclass('xcontrol.central_tasks') IS NULL
    OR to_regclass('xcontrol.central_config_versions') IS NULL
    OR to_regclass('xstudio.studio_operations') IS NULL
    OR to_regclass('xcontrol.central_postbox_items') IS NULL THEN
  RAISE EXCEPTION 'Install central control, content, studio and postbox first';
 END IF;
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='xstudio_publication_requester') THEN
  CREATE ROLE xstudio_publication_requester NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
 END IF;
 IF EXISTS (SELECT FROM pg_roles WHERE rolname='xstudio_publication_requester'
   AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) THEN
  RAISE EXCEPTION 'Unexpected publication requester privileges';
 END IF;
END $preflight$;
SET LOCAL search_path TO xstudio,pg_catalog;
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
GRANT USAGE ON SCHEMA xstudio TO xstudio_publication_requester,xcontrol_worker;
GRANT SELECT ON studio_drafts TO xstudio_publication_requester;
GRANT SELECT,INSERT ON studio_publications TO xstudio_publication_requester;
GRANT SELECT ON studio_publications TO xstudio_reader,xstudio_editor;
GRANT SELECT,UPDATE(status,result_json,updated_at) ON studio_publications TO xstudio_reviewer,xcontrol_worker;
GRANT SELECT ON studio_operations TO xcontrol_worker;
DROP POLICY IF EXISTS studio_drafts_publication_read ON studio_drafts;
CREATE POLICY studio_drafts_publication_read ON studio_drafts FOR SELECT TO xstudio_publication_requester USING(true);
ALTER TABLE studio_publications ENABLE ROW LEVEL SECURITY;
ALTER TABLE studio_publications FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS studio_publications_read ON studio_publications;
CREATE POLICY studio_publications_read ON studio_publications FOR SELECT
 TO xstudio_reader,xstudio_editor,xstudio_reviewer,xstudio_publication_requester,xcontrol_worker USING(true);
DROP POLICY IF EXISTS studio_publications_request ON studio_publications;
CREATE POLICY studio_publications_request ON studio_publications FOR INSERT TO xstudio_publication_requester
 WITH CHECK(status='requested' AND result_json='{}');
DROP POLICY IF EXISTS studio_publications_process ON studio_publications;
CREATE POLICY studio_publications_process ON studio_publications FOR UPDATE TO xstudio_reviewer,xcontrol_worker
 USING(status IN ('requested','ready')) WITH CHECK(status IN ('ready','rejected','expired','unknown'));
DROP POLICY IF EXISTS studio_operations_central_read ON studio_operations;
CREATE POLICY studio_operations_central_read ON studio_operations FOR SELECT TO xcontrol_worker USING(true);
GRANT UPDATE(used) ON xautoposter.news TO xcontrol_worker;
-- The existing guarded backup identity already uses BYPASSRLS. Preserve its
-- attributes and restore-policy dependencies; grant only this new table read.
DO $backup$ BEGIN
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='xcentral_backup_login') THEN
  IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='xcentral_backup_login' AND rolbypassrls) THEN
   RAISE EXCEPTION 'Existing backup role needs separately reviewed RLS coverage';
  END IF;
  GRANT SELECT ON xstudio.studio_publications TO xcentral_backup_login;
 END IF;
END $backup$;

-- Preserve all existing postbox rows and their model-score distinction.
ALTER TABLE xautoposter.posts ADD COLUMN IF NOT EXISTS review_mode TEXT NOT NULL DEFAULT 'model';
ALTER TABLE xautoposter.posts ALTER COLUMN quality_score DROP NOT NULL;
ALTER TABLE xautoposter.posts ALTER COLUMN value_score DROP NOT NULL;
ALTER TABLE xautoposter.posts DROP CONSTRAINT IF EXISTS posts_review_mode_check;
ALTER TABLE xautoposter.posts ADD CONSTRAINT posts_review_mode_check CHECK(review_mode IN ('model','owner_manual','github_postbox'));
ALTER TABLE xautoposter.posts DROP CONSTRAINT IF EXISTS posts_review_authority;
ALTER TABLE xautoposter.posts ADD CONSTRAINT posts_review_authority CHECK(
 (review_mode='model' AND quality_score IS NOT NULL AND value_score IS NOT NULL)
 OR (review_mode IN ('owner_manual','github_postbox') AND quality_score IS NULL AND value_score IS NULL));

SET LOCAL search_path TO xcontrol,pg_catalog;
ALTER TABLE central_tasks DROP CONSTRAINT IF EXISTS central_tasks_kind_check;
ALTER TABLE central_tasks ADD CONSTRAINT central_tasks_kind_check CHECK(kind IN (
 'diagnostic_snapshot','collect_tikhub','build_topics','generate_text','audit_text','generate_image',
 'approve_draft','publish_inventory','reconcile','apply_config','connection_test','service_action',
 'backup','verify_backup','edit_draft','freeze_draft','cancel_local','host_media','review_image',
 'edit_topic','merge_topics','split_topic','block_source','set_runtime_pause','edit_remote','cancel_remote',
 'credential_change','release_preflight','deploy_release','rollback_release','sync_postbox',
 'approve_postbox','reject_postbox','publish_now','publish_studio'));
-- A worker can relay only a real, newly confirmed request. It cannot claim a
-- generic owner identity or use this permission to enqueue all-inventory work.
DROP POLICY IF EXISTS central_tasks_studio_insert ON central_tasks;
CREATE POLICY central_tasks_studio_insert ON central_tasks FOR INSERT TO xcontrol_worker WITH CHECK (
 kind='publish_studio' AND status='queued' AND revision=1 AND attempt=0 AND max_attempts=1
 AND lease_token IS NULL AND lease_expires_at IS NULL AND result_json IS NULL AND error_code IS NULL
 AND EXISTS(SELECT FROM xstudio.studio_publications p JOIN central_config_versions v ON v.version=config_version
   JOIN central_config c ON c.id=1 AND c.applied_version=v.version AND c.desired_version=v.version
   WHERE p.id=central_tasks.payload_json::jsonb->>'publication_id' AND p.status='requested'
    AND p.payload_json::jsonb->>'version'='2' AND p.created_at>v.created_at
    AND p.created_at<=central_tasks.created_at
    AND central_tasks.payload_json::jsonb=jsonb_build_object('publication_id',p.id)
    AND central_tasks.actor='studio:'||encode(sha256(convert_to(p.owner_sub,'UTF8')),'hex')));
DROP POLICY IF EXISTS central_operations_studio_insert ON central_operations;
CREATE POLICY central_operations_studio_insert ON central_operations FOR INSERT TO xcontrol_worker WITH CHECK (
 kind='enqueue_task' AND response_json::jsonb->>'kind'='enqueue_task'
 AND EXISTS(SELECT FROM central_tasks t WHERE t.id=central_operations.response_json::jsonb->>'task_id'
   AND t.kind='publish_studio' AND t.actor ~ '^studio:[a-f0-9]{64}$'));
DROP POLICY IF EXISTS central_audit_studio_insert ON central_audit;
CREATE POLICY central_audit_studio_insert ON central_audit FOR INSERT TO xcontrol_worker WITH CHECK (
 kind='publish_studio' AND EXISTS(SELECT FROM central_tasks t WHERE t.id=target_id
   AND t.kind='publish_studio' AND t.actor=central_audit.actor AND t.actor ~ '^studio:[a-f0-9]{64}$'));
DROP POLICY IF EXISTS central_events_studio_insert ON central_events;
CREATE POLICY central_events_studio_insert ON central_events FOR INSERT TO xcontrol_worker WITH CHECK (
 code='task_queued' AND EXISTS(SELECT FROM central_tasks t WHERE t.id=target_id
   AND t.kind='publish_studio' AND t.actor ~ '^studio:[a-f0-9]{64}$'));
COMMIT;
