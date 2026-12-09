-- Explicit reviewed upgrade, after central-control/content-workbench/central-content.
-- Not run at startup. No new LOGIN, membership, source switch or publishing gate.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
DO $preflight$ BEGIN
 IF to_regclass('xautoposter.news') IS NULL
    OR to_regclass('xautoposter.content_jobs') IS NULL
    OR to_regclass('xstudio.studio_briefs') IS NULL
    OR to_regclass('xcontrol.central_sources') IS NULL THEN
  RAISE EXCEPTION 'Install central control, content and private studio first';
 END IF;
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='xcontrol_worker')
    OR EXISTS(SELECT FROM pg_roles WHERE rolname='xcontrol_worker'
      AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) THEN
  RAISE EXCEPTION 'Existing restricted central worker role required';
 END IF;
END $preflight$;

-- Source preparation preserves the original timestamps and metadata. It may
-- insert source fields, never mark a source evaluated or supply a used value.
GRANT INSERT(id,source_id,url,title,summary,published_at,trust,primary_source,
             publisher,title_hash,fetched_at) ON xautoposter.news TO xcontrol_worker;
-- Manual source-only jobs are immutable: repeated preparation validates the
-- existing row. The private path does not need generic pipeline UPSERT rights.
GRANT SELECT ON xautoposter.content_jobs TO xcontrol_worker;
GRANT INSERT(id,config_hash,status,payload_json,expires_at,created_at,updated_at)
 ON xautoposter.content_jobs TO xcontrol_worker;
COMMIT;
