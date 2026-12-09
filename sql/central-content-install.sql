-- Explicit installation after central-control and content-workbench schemas.
-- No role memberships, credentials or automatic startup migrations.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
DO $preconditions$ BEGIN
 IF to_regclass('xcontrol.central_control') IS NULL OR to_regclass('xstudio.studio_drafts') IS NULL THEN
  RAISE EXCEPTION 'Install central control and existing workbench first';
 END IF;
END $preconditions$;
SET LOCAL search_path TO xcontrol,pg_catalog;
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
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_sources'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_sources FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_sources FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_sources FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_sources FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_sources TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_sources TO xcontrol_worker;
GRANT UPDATE ON central_sources TO xcontrol_worker;
ALTER TABLE central_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_sources FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_sources_read ON central_sources;
CREATE POLICY central_sources_read ON central_sources FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_sources_insert ON central_sources;
CREATE POLICY central_sources_insert ON central_sources FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_sources_update ON central_sources;
CREATE POLICY central_sources_update ON central_sources FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_source_revisions'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_source_revisions FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_source_revisions FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_source_revisions FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_source_revisions FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_source_revisions TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_source_revisions TO xcontrol_worker;

ALTER TABLE central_source_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_source_revisions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_source_revisions_read ON central_source_revisions;
CREATE POLICY central_source_revisions_read ON central_source_revisions FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_source_revisions_insert ON central_source_revisions;
CREATE POLICY central_source_revisions_insert ON central_source_revisions FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_source_revisions_update ON central_source_revisions;
CREATE POLICY central_source_revisions_update ON central_source_revisions FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_metric_snapshots'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_metric_snapshots FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_metric_snapshots FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_metric_snapshots FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_metric_snapshots FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_metric_snapshots TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_metric_snapshots TO xcontrol_worker;

ALTER TABLE central_metric_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_metric_snapshots FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_metric_snapshots_read ON central_metric_snapshots;
CREATE POLICY central_metric_snapshots_read ON central_metric_snapshots FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_metric_snapshots_insert ON central_metric_snapshots;
CREATE POLICY central_metric_snapshots_insert ON central_metric_snapshots FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_metric_snapshots_update ON central_metric_snapshots;
CREATE POLICY central_metric_snapshots_update ON central_metric_snapshots FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_collection_cursors'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_collection_cursors FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_collection_cursors FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_collection_cursors FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_collection_cursors FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_collection_cursors TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_collection_cursors TO xcontrol_worker;
GRANT UPDATE ON central_collection_cursors TO xcontrol_worker;
ALTER TABLE central_collection_cursors ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_collection_cursors FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_collection_cursors_read ON central_collection_cursors;
CREATE POLICY central_collection_cursors_read ON central_collection_cursors FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_collection_cursors_insert ON central_collection_cursors;
CREATE POLICY central_collection_cursors_insert ON central_collection_cursors FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_collection_cursors_update ON central_collection_cursors;
CREATE POLICY central_collection_cursors_update ON central_collection_cursors FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_topics'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_topics FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_topics FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_topics FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_topics FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_topics TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_topics TO xcontrol_worker;
GRANT UPDATE ON central_topics TO xcontrol_worker;
ALTER TABLE central_topics ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_topics FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_topics_read ON central_topics;
CREATE POLICY central_topics_read ON central_topics FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_topics_insert ON central_topics;
CREATE POLICY central_topics_insert ON central_topics FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_topics_update ON central_topics;
CREATE POLICY central_topics_update ON central_topics FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_evidence'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_evidence FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_evidence FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_evidence FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_evidence FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_evidence TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_evidence TO xcontrol_worker;

ALTER TABLE central_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_evidence FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_evidence_read ON central_evidence;
CREATE POLICY central_evidence_read ON central_evidence FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_evidence_insert ON central_evidence;
CREATE POLICY central_evidence_insert ON central_evidence FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_evidence_update ON central_evidence;
CREATE POLICY central_evidence_update ON central_evidence FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_draft_meta'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_draft_meta FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_draft_meta FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_draft_meta FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_draft_meta FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_draft_meta TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_draft_meta TO xcontrol_worker;
GRANT UPDATE ON central_draft_meta TO xcontrol_worker;
ALTER TABLE central_draft_meta ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_draft_meta FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_draft_meta_read ON central_draft_meta;
CREATE POLICY central_draft_meta_read ON central_draft_meta FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_draft_meta_insert ON central_draft_meta;
CREATE POLICY central_draft_meta_insert ON central_draft_meta FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_draft_meta_update ON central_draft_meta;
CREATE POLICY central_draft_meta_update ON central_draft_meta FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_content_audits'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_content_audits FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_content_audits FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_content_audits FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_content_audits FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_content_audits TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_content_audits TO xcontrol_worker;

ALTER TABLE central_content_audits ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_content_audits FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_content_audits_read ON central_content_audits;
CREATE POLICY central_content_audits_read ON central_content_audits FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_content_audits_insert ON central_content_audits;
CREATE POLICY central_content_audits_insert ON central_content_audits FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_content_audits_update ON central_content_audits;
CREATE POLICY central_content_audits_update ON central_content_audits FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_assets'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_assets FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_assets FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_assets FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_assets FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_assets TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_assets TO xcontrol_worker;
GRANT UPDATE ON central_assets TO xcontrol_worker;
ALTER TABLE central_assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_assets FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_assets_read ON central_assets;
CREATE POLICY central_assets_read ON central_assets FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_assets_insert ON central_assets;
CREATE POLICY central_assets_insert ON central_assets FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_assets_update ON central_assets;
CREATE POLICY central_assets_update ON central_assets FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_asset_refs'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_asset_refs FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_asset_refs FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_asset_refs FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_asset_refs FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_asset_refs TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_asset_refs TO xcontrol_worker;

ALTER TABLE central_asset_refs ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_asset_refs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_asset_refs_read ON central_asset_refs;
CREATE POLICY central_asset_refs_read ON central_asset_refs FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_asset_refs_insert ON central_asset_refs;
CREATE POLICY central_asset_refs_insert ON central_asset_refs FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_asset_refs_update ON central_asset_refs;
CREATE POLICY central_asset_refs_update ON central_asset_refs FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_topic_rules'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_topic_rules FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_topic_rules FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_topic_rules FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_topic_rules FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_topic_rules TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_topic_rules TO xcontrol_worker;
GRANT UPDATE ON central_topic_rules TO xcontrol_worker;
ALTER TABLE central_topic_rules ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_topic_rules FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_topic_rules_read ON central_topic_rules;
CREATE POLICY central_topic_rules_read ON central_topic_rules FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_topic_rules_insert ON central_topic_rules;
CREATE POLICY central_topic_rules_insert ON central_topic_rules FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_topic_rules_update ON central_topic_rules;
CREATE POLICY central_topic_rules_update ON central_topic_rules FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_discovery_hints'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_discovery_hints FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_discovery_hints FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_discovery_hints FROM %I',c,r);
  END LOOP;
 END LOOP;
END $columns$;
REVOKE ALL ON central_discovery_hints FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_discovery_hints TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON central_discovery_hints TO xcontrol_worker;
GRANT UPDATE ON central_discovery_hints TO xcontrol_worker;
ALTER TABLE central_discovery_hints ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_discovery_hints FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_discovery_hints_read ON central_discovery_hints;
CREATE POLICY central_discovery_hints_read ON central_discovery_hints FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_discovery_hints_insert ON central_discovery_hints;
CREATE POLICY central_discovery_hints_insert ON central_discovery_hints FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_discovery_hints_update ON central_discovery_hints;
CREATE POLICY central_discovery_hints_update ON central_discovery_hints FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $runtime_acl$ DECLARE qualified text; schema_name text; table_name text; c text; r text; BEGIN
 FOREACH qualified IN ARRAY ARRAY['xstudio.studio_briefs','xstudio.studio_drafts','xstudio.studio_revisions',
  'xautoposter.posts','xautoposter.topics','xautoposter.control','xautoposter.runs','xautoposter.api_usage',
  'xautoposter.cooldowns','xautoposter.events','xautoposter.news'] LOOP
  schema_name:=split_part(qualified,'.',1); table_name:=split_part(qualified,'.',2);
  FOREACH r IN ARRAY ARRAY['xcontrol_reader','xcontrol_operator','xcontrol_worker'] LOOP
   EXECUTE format('REVOKE ALL ON %I.%I FROM %I',schema_name,table_name,r);
   FOR c IN SELECT attname FROM pg_attribute WHERE attrelid=qualified::regclass AND attnum>0 AND NOT attisdropped LOOP
    EXECUTE format('REVOKE ALL (%I) ON %I.%I FROM %I',c,schema_name,table_name,r);
   END LOOP;
  END LOOP;
 END LOOP;
END $runtime_acl$;
GRANT USAGE ON SCHEMA xstudio,xautoposter TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON xstudio.studio_briefs,xstudio.studio_drafts,xstudio.studio_revisions TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON xstudio.studio_briefs,xstudio.studio_drafts,xstudio.studio_revisions TO xcontrol_worker;
GRANT UPDATE(current_revision,status,updated_at,reviewed_at,rejection_code,approval_post_id) ON xstudio.studio_drafts TO xcontrol_worker;
-- Existing publisher ledger remains canonical. Runtime worker memberships are
-- reviewed separately; the console operator cannot insert ready posts directly.
GRANT SELECT ON xautoposter.posts,xautoposter.topics TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT INSERT ON xautoposter.posts,xautoposter.topics TO xcontrol_worker;
GRANT SELECT ON xautoposter.control,xautoposter.runs,xautoposter.api_usage,xautoposter.cooldowns,xautoposter.events,xautoposter.news TO xcontrol_worker;
GRANT INSERT ON xautoposter.runs,xautoposter.api_usage,xautoposter.cooldowns,xautoposter.events TO xcontrol_worker;
GRANT UPDATE(status,finished_at,stats_json,error) ON xautoposter.runs TO xcontrol_worker;
GRANT UPDATE(paused,reason,updated_at) ON xautoposter.control TO xcontrol_worker;
GRANT UPDATE(status,due_at,buffer_id,submitted_at,published_at,error,updated_at,evidence_json) ON xautoposter.posts TO xcontrol_worker;
GRANT UPDATE(effective_usd,input_tokens,output_tokens,result) ON xautoposter.api_usage TO xcontrol_worker;
GRANT UPDATE(until_at) ON xautoposter.cooldowns TO xcontrol_worker;
DO $studio_policies$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['studio_briefs','studio_drafts','studio_revisions'] LOOP
  EXECUTE format('DROP POLICY IF EXISTS central_private_read ON xstudio.%I',t);
  EXECUTE format('CREATE POLICY central_private_read ON xstudio.%I FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true)',t);
  EXECUTE format('DROP POLICY IF EXISTS central_worker_insert ON xstudio.%I',t);
  EXECUTE format('CREATE POLICY central_worker_insert ON xstudio.%I FOR INSERT TO xcontrol_worker WITH CHECK (true)',t);
 END LOOP;
END $studio_policies$;
DROP POLICY IF EXISTS central_worker_update ON xstudio.studio_drafts;
CREATE POLICY central_worker_update ON xstudio.studio_drafts FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DO $public_revoke$ DECLARE r text; t text; BEGIN
 FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
  FOREACH t IN ARRAY ARRAY['central_sources','central_source_revisions','central_metric_snapshots','central_collection_cursors','central_topics','central_evidence','central_draft_meta','central_content_audits','central_assets','central_asset_refs','central_topic_rules','central_discovery_hints'] LOOP
   EXECUTE format('REVOKE ALL ON xcontrol.%I FROM %I',t,r);
  END LOOP;
 END LOOP;
END $public_revoke$;
COMMIT;
