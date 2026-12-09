-- REVIEW REQUIRED: install separately with a schema owner, never from worker startup.
-- No application role memberships are granted here. Existing schemas/config stay untouched.
BEGIN;
SELECT pg_advisory_xact_lock(739102458);
CREATE SCHEMA IF NOT EXISTS xstudio;
REVOKE ALL ON SCHEMA xstudio FROM PUBLIC;
DO $roles$ BEGIN
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='xstudio_reader') THEN CREATE ROLE xstudio_reader NOLOGIN; END IF;
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='xstudio_editor') THEN CREATE ROLE xstudio_editor NOLOGIN; END IF;
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='xstudio_reviewer') THEN CREATE ROLE xstudio_reviewer NOLOGIN; END IF;
 IF EXISTS (SELECT FROM pg_roles WHERE rolname IN ('xstudio_reader','xstudio_editor','xstudio_reviewer')
             AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) THEN
  RAISE EXCEPTION 'Existing studio role privileges require manual review';
 END IF;
 IF EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member
             WHERE r.rolname IN ('xstudio_reader','xstudio_editor','xstudio_reviewer')) THEN
  RAISE EXCEPTION 'Existing studio role inheritance requires manual review';
 END IF;
END $roles$;
SET LOCAL search_path TO xstudio,pg_catalog;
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

REVOKE ALL ON ALL TABLES IN SCHEMA xstudio FROM PUBLIC;
GRANT USAGE ON SCHEMA xstudio TO xstudio_reader,xstudio_editor,xstudio_reviewer;
GRANT SELECT ON ALL TABLES IN SCHEMA xstudio TO xstudio_reader,xstudio_editor,xstudio_reviewer;
GRANT INSERT ON studio_briefs TO xstudio_reviewer;
GRANT INSERT ON studio_drafts,studio_revisions,studio_operations TO xstudio_editor,xstudio_reviewer;
GRANT UPDATE(current_revision,status,updated_at,submitted_at,rejection_code,reviewed_at,audit_usage_id) ON studio_drafts TO xstudio_editor;
GRANT UPDATE ON studio_drafts,studio_operations TO xstudio_reviewer;
-- No DELETE, schema CREATE, credential or publisher-table permissions.
ALTER TABLE studio_briefs ENABLE ROW LEVEL SECURITY;
ALTER TABLE studio_briefs FORCE ROW LEVEL SECURITY;
CREATE POLICY studio_briefs_read ON studio_briefs FOR SELECT TO xstudio_reader,xstudio_editor,xstudio_reviewer USING (true);
CREATE POLICY studio_briefs_reviewer_insert ON studio_briefs FOR INSERT TO xstudio_reviewer WITH CHECK (true);
ALTER TABLE studio_drafts ENABLE ROW LEVEL SECURITY;
ALTER TABLE studio_drafts FORCE ROW LEVEL SECURITY;
CREATE POLICY studio_drafts_read ON studio_drafts FOR SELECT TO xstudio_reader,xstudio_editor,xstudio_reviewer USING (true);
CREATE POLICY studio_drafts_reviewer_insert ON studio_drafts FOR INSERT TO xstudio_reviewer WITH CHECK (true);
CREATE POLICY studio_drafts_reviewer_update ON studio_drafts FOR UPDATE TO xstudio_reviewer USING (true) WITH CHECK (true);
ALTER TABLE studio_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE studio_revisions FORCE ROW LEVEL SECURITY;
CREATE POLICY studio_revisions_read ON studio_revisions FOR SELECT TO xstudio_reader,xstudio_editor,xstudio_reviewer USING (true);
CREATE POLICY studio_revisions_reviewer_insert ON studio_revisions FOR INSERT TO xstudio_reviewer WITH CHECK (true);
ALTER TABLE studio_operations ENABLE ROW LEVEL SECURITY;
ALTER TABLE studio_operations FORCE ROW LEVEL SECURITY;
CREATE POLICY studio_operations_read ON studio_operations FOR SELECT TO xstudio_reader,xstudio_editor,xstudio_reviewer USING (true);
CREATE POLICY studio_operations_reviewer_insert ON studio_operations FOR INSERT TO xstudio_reviewer WITH CHECK (true);
CREATE POLICY studio_operations_reviewer_update ON studio_operations FOR UPDATE TO xstudio_reviewer USING (true) WITH CHECK (true);
CREATE POLICY studio_drafts_editor_insert ON studio_drafts FOR INSERT TO xstudio_editor
 WITH CHECK (version=1 AND current_revision=1 AND status='editing' AND approval_post_id IS NULL AND audit_usage_id IS NULL AND reviewed_at IS NULL);
CREATE POLICY studio_drafts_editor_update ON studio_drafts FOR UPDATE TO xstudio_editor
 USING (status IN ('editing','queued','rejected') AND approval_post_id IS NULL)
 WITH CHECK (status IN ('editing','queued') AND approval_post_id IS NULL AND audit_usage_id IS NULL AND reviewed_at IS NULL);
CREATE POLICY studio_revisions_editor_insert ON studio_revisions FOR INSERT TO xstudio_editor
 WITH CHECK (producer IN ('chatgpt','console') AND EXISTS(SELECT 1 FROM studio_drafts d WHERE d.id=studio_revisions.draft_id AND d.current_revision=studio_revisions.version AND d.status='editing'));
CREATE POLICY studio_operations_editor_insert ON studio_operations FOR INSERT TO xstudio_editor
 WITH CHECK (kind IN ('create','revise','submit') AND status='complete');
COMMIT;
