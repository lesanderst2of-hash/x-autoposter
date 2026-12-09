-- Explicit additive migration; no LOGIN, token, service or provider operation.
-- Repository bytes confer no authority. Only the owner console or its immutable
-- explicit policy can approve ready inventory; the original publisher stays sole.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
SET LOCAL search_path TO xcontrol,pg_catalog;
DO $prerequisites$ BEGIN
 IF to_regclass('xcontrol.central_config_versions') IS NULL
  OR to_regclass('xcontrol.central_audit') IS NULL OR to_regclass('xautoposter.posts') IS NULL THEN
  RAISE EXCEPTION 'Install central control, history and core before postbox';
 END IF;
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='xcontrol_worker' AND NOT rolcanlogin
   AND NOT rolsuper AND NOT rolbypassrls AND NOT rolcreatedb AND NOT rolcreaterole) THEN
  RAISE EXCEPTION 'Postbox requires independently restricted central roles';
 END IF;
END $prerequisites$;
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
ALTER TABLE central_postbox_cleanup DROP CONSTRAINT IF EXISTS central_postbox_cleanup_post_id_revision_key;
CREATE UNIQUE INDEX IF NOT EXISTS central_postbox_cleanup_attempt ON central_postbox_cleanup(post_id,revision,attempt);
DO $acl$ DECLARE table_name TEXT; col TEXT; BEGIN
 FOREACH table_name IN ARRAY ARRAY['central_postbox_items','central_postbox_sync','central_postbox_cleanup'] LOOP
  EXECUTE format('REVOKE ALL ON %I FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker',table_name);
  FOR col IN SELECT attname FROM pg_attribute WHERE attrelid=to_regclass('xcontrol.'||table_name)
   AND attnum>0 AND NOT attisdropped LOOP
   EXECUTE format('REVOKE ALL (%I) ON %I FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker',col,table_name);
  END LOOP;
  EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',table_name);
  EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY',table_name);
  EXECUTE format('GRANT SELECT ON %I TO xcontrol_reader,xcontrol_operator,xcontrol_worker',table_name);
  EXECUTE format('DROP POLICY IF EXISTS postbox_read ON %I',table_name);
  EXECUTE format('CREATE POLICY postbox_read ON %I FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING(true)',table_name);
 END LOOP;
END $acl$;
GRANT INSERT ON central_postbox_items,central_postbox_sync,central_postbox_cleanup TO xcontrol_worker;
GRANT UPDATE(status,accepted_json,core_post_id,rejection_code,updated_at,hosting_state,hosted_json,hosting_error) ON central_postbox_items TO xcontrol_worker;
GRANT UPDATE(source_commit,source_tree,status,imported_count,error_code,finished_at) ON central_postbox_sync TO xcontrol_worker;
GRANT UPDATE(status,new_commit,error_code,updated_at) ON central_postbox_cleanup TO xcontrol_worker;
DROP POLICY IF EXISTS postbox_import ON central_postbox_items;
CREATE POLICY postbox_import ON central_postbox_items FOR INSERT TO xcontrol_worker
 WITH CHECK(status='pending' AND accepted_json IS NULL AND core_post_id IS NULL AND rejection_code IS NULL);
DROP POLICY IF EXISTS postbox_decide ON central_postbox_items;
CREATE POLICY postbox_decide ON central_postbox_items FOR UPDATE TO xcontrol_worker
 USING(status='pending') WITH CHECK(
  status='pending' AND accepted_json IS NULL AND core_post_id IS NULL
  OR
  status='accepted' AND accepted_json IS NOT NULL AND core_post_id IS NOT NULL AND (
   EXISTS(SELECT FROM central_config c WHERE c.id=1 AND c.desired_version=c.applied_version
    AND c.applied_json::jsonb #>> '{postbox,enabled}'='true'
    AND c.applied_json::jsonb #>> '{postbox,auto_accept}'='true'
    AND central_postbox_items.manifest_json::jsonb->>'ready'='true'
    AND central_postbox_items.accepted_json::jsonb->>'owner'='system:postbox:'||c.applied_version::text
    AND central_postbox_items.accepted_json::jsonb->>'config_version'=c.applied_version::text)
   OR EXISTS(SELECT FROM central_tasks t JOIN central_audit a ON a.target_id=t.id
    JOIN central_operations o ON o.id=a.operation_id WHERE t.kind='approve_postbox' AND t.status='running'
    AND t.cancel_requested=0 AND t.lease_expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS')
    AND t.actor NOT LIKE 'system:%' AND a.actor=t.actor AND a.kind IN ('approve_postbox','enqueue_task')
    AND o.kind='enqueue_task' AND o.response_json::jsonb->>'task_id'=t.id
    AND t.payload_json::jsonb->>'post_id'=central_postbox_items.post_id
    AND t.payload_json::jsonb->>'expected_revision'=central_postbox_items.revision::text
    AND central_postbox_items.accepted_json::jsonb->>'command_task_id'=t.id
    AND central_postbox_items.accepted_json::jsonb->>'owner'=t.actor))
  OR status='rejected' AND core_post_id IS NULL AND accepted_json IS NULL AND EXISTS(
   SELECT FROM central_tasks t JOIN central_audit a ON a.target_id=t.id
   JOIN central_operations o ON o.id=a.operation_id WHERE t.kind='reject_postbox' AND t.status='running'
    AND t.cancel_requested=0 AND t.lease_expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS')
    AND t.actor NOT LIKE 'system:%' AND a.actor=t.actor AND a.kind IN ('reject_postbox','enqueue_task')
    AND o.kind='enqueue_task' AND o.response_json::jsonb->>'task_id'=t.id
    AND t.payload_json::jsonb->>'post_id'=central_postbox_items.post_id
    AND t.payload_json::jsonb->>'expected_revision'=central_postbox_items.revision::text));
DROP POLICY IF EXISTS postbox_sync_insert ON central_postbox_sync;
CREATE POLICY postbox_sync_insert ON central_postbox_sync FOR INSERT TO xcontrol_worker WITH CHECK(status='running');
DROP POLICY IF EXISTS postbox_sync_update ON central_postbox_sync;
CREATE POLICY postbox_sync_update ON central_postbox_sync FOR UPDATE TO xcontrol_worker USING(status='running') WITH CHECK(status IN ('succeeded','failed'));
DROP POLICY IF EXISTS postbox_cleanup_insert ON central_postbox_cleanup;
CREATE POLICY postbox_cleanup_insert ON central_postbox_cleanup FOR INSERT TO xcontrol_worker WITH CHECK(status='pending');
DROP POLICY IF EXISTS postbox_cleanup_update ON central_postbox_cleanup;
CREATE POLICY postbox_cleanup_update ON central_postbox_cleanup FOR UPDATE TO xcontrol_worker USING(status IN ('pending','uncertain')) WITH CHECK(status IN ('pending','uncertain','succeeded','conflict','unavailable'));
-- The separate root broker can only inspect these exact cleanup proofs. Its
-- task/config/core grants are installed in the separately reviewed manager SQL.
GRANT SELECT(post_id,revision,status,source_commit,source_path,files_json,content_hash,accepted_json,core_post_id) ON central_postbox_items TO xcontrol_manager;
GRANT SELECT ON central_postbox_cleanup TO xcontrol_manager;
DROP POLICY IF EXISTS postbox_manager_items ON central_postbox_items;
CREATE POLICY postbox_manager_items ON central_postbox_items FOR SELECT TO xcontrol_manager USING(status='accepted');
DROP POLICY IF EXISTS postbox_manager_cleanup ON central_postbox_cleanup;
CREATE POLICY postbox_manager_cleanup ON central_postbox_cleanup FOR SELECT TO xcontrol_manager USING(true);

-- Exactly the existing two review constraints gain a distinct owner-supplied mode.
-- Older live core schemas predate owner modes. Existing rows remain model;
-- never fabricate editorial scores to make a historical row satisfy the gate.
ALTER TABLE xautoposter.posts ADD COLUMN IF NOT EXISTS review_mode TEXT NOT NULL DEFAULT 'model';
ALTER TABLE xautoposter.posts ALTER COLUMN quality_score DROP NOT NULL;
ALTER TABLE xautoposter.posts ALTER COLUMN value_score DROP NOT NULL;
ALTER TABLE xautoposter.posts DROP CONSTRAINT IF EXISTS posts_review_mode_check;
ALTER TABLE xautoposter.posts ADD CONSTRAINT posts_review_mode_check CHECK(review_mode IN ('model','owner_manual','github_postbox'));
ALTER TABLE xautoposter.posts DROP CONSTRAINT IF EXISTS posts_review_authority;
ALTER TABLE xautoposter.posts ADD CONSTRAINT posts_review_authority CHECK(
 (review_mode='model' AND quality_score IS NOT NULL AND value_score IS NOT NULL)
 OR (review_mode IN ('owner_manual','github_postbox') AND quality_score IS NULL AND value_score IS NULL));
ALTER TABLE central_tasks DROP CONSTRAINT IF EXISTS central_tasks_kind_check;
ALTER TABLE central_tasks ADD CONSTRAINT central_tasks_kind_check CHECK(kind IN (
 'diagnostic_snapshot','collect_tikhub','build_topics','generate_text','audit_text','generate_image',
 'host_media','review_image','approve_draft','publish_inventory','reconcile','apply_config','connection_test',
 'service_action','backup','verify_backup','edit_draft','freeze_draft','cancel_local','edit_topic',
 'merge_topics','split_topic','block_source','set_runtime_pause','edit_remote','cancel_remote',
 'credential_change','release_preflight','deploy_release','rollback_release','sync_postbox','approve_postbox','reject_postbox','publish_now','publish_studio'));
INSERT INTO central_switches(module,revision,desired_paused,updated_at)
 VALUES('postbox',1,1,to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'))
 ON CONFLICT(module) DO NOTHING;
-- Independent root broker reads only publication bindings; no GitHub write
-- credential or application mutation privilege is granted to any DB role.
GRANT SELECT(text) ON central_postbox_items TO xcontrol_manager;
GRANT USAGE ON SCHEMA xautoposter TO xcontrol_manager;
GRANT SELECT(id,text,text_hash,evidence_json,review_mode,status,buffer_id,published_at)
 ON xautoposter.posts TO xcontrol_manager;
DROP POLICY IF EXISTS postbox_manager_publications ON xautoposter.posts;
CREATE POLICY postbox_manager_publications ON xautoposter.posts FOR SELECT TO xcontrol_manager
 USING(review_mode='github_postbox' AND status='published');
-- Also upgrade an already installed manager in place. Do not rerun the base
-- manager installer (which resets its historical ACLs) on a live installation.
GRANT SELECT ON central_config,central_config_versions,central_switches TO xcontrol_manager;
DROP POLICY IF EXISTS central_manager_config ON central_config;
CREATE POLICY central_manager_config ON central_config FOR SELECT TO xcontrol_manager USING(true);
DROP POLICY IF EXISTS central_manager_versions ON central_config_versions;
CREATE POLICY central_manager_versions ON central_config_versions FOR SELECT TO xcontrol_manager USING(true);
DROP POLICY IF EXISTS central_manager_switches ON central_switches;
CREATE POLICY central_manager_switches ON central_switches FOR SELECT TO xcontrol_manager USING(true);
DROP POLICY IF EXISTS central_manager_tasks ON central_tasks;
CREATE POLICY central_manager_tasks ON central_tasks FOR SELECT TO xcontrol_manager
 USING(kind IN ('service_action','backup','verify_backup','release_preflight','deploy_release','rollback_release','sync_postbox','approve_postbox'));
DROP POLICY IF EXISTS central_manager_operations ON central_operations;
CREATE POLICY central_manager_operations ON central_operations FOR SELECT TO xcontrol_manager
 USING(kind IN ('enqueue_task','set_config'));
DROP POLICY IF EXISTS central_manager_audit ON central_audit;
CREATE POLICY central_manager_audit ON central_audit FOR SELECT TO xcontrol_manager
 USING(kind IN ('enqueue_task','service_action','backup','verify_backup','release_preflight','deploy_release','rollback_release','sync_postbox','approve_postbox','set_config'));

-- The worker planner must be able to persist the complete postbox command
-- transaction, not just satisfy central_tasks.kind. Keep the original kinds,
-- queued-only initial state and task-bound immutable operation/audit/event
-- predicates; owner approval and maintenance commands remain excluded.
DROP POLICY IF EXISTS central_tasks_planner_insert ON central_tasks;
CREATE POLICY central_tasks_planner_insert ON central_tasks FOR INSERT TO xcontrol_worker WITH CHECK (
 actor='system:planner' AND kind IN ('collect_tikhub','build_topics','generate_text','audit_text','publish_inventory','sync_postbox','reconcile') AND status='queued' AND revision=1 AND attempt=0
 AND lease_token IS NULL AND lease_expires_at IS NULL AND result_json IS NULL AND error_code IS NULL);
DROP POLICY IF EXISTS central_operations_planner_insert ON central_operations;
CREATE POLICY central_operations_planner_insert ON central_operations FOR INSERT TO xcontrol_worker WITH CHECK (
 kind='enqueue_task' AND response_json::jsonb->>'kind'='enqueue_task'
 AND EXISTS(SELECT FROM central_tasks t WHERE t.id=central_operations.response_json::jsonb->>'task_id'
  AND t.actor='system:planner' AND t.kind IN ('collect_tikhub','build_topics','generate_text','audit_text','publish_inventory','sync_postbox','reconcile')));
DROP POLICY IF EXISTS central_audit_planner_insert ON central_audit;
CREATE POLICY central_audit_planner_insert ON central_audit FOR INSERT TO xcontrol_worker WITH CHECK (
 actor='system:planner' AND kind IN ('collect_tikhub','build_topics','generate_text','audit_text','publish_inventory','sync_postbox','reconcile')
 AND EXISTS(SELECT FROM central_tasks t WHERE t.id=target_id AND t.actor='system:planner' AND t.kind=central_audit.kind));
DROP POLICY IF EXISTS central_events_planner_insert ON central_events;
CREATE POLICY central_events_planner_insert ON central_events FOR INSERT TO xcontrol_worker WITH CHECK (
 code='task_queued' AND EXISTS(SELECT FROM central_tasks t WHERE t.id=target_id
  AND t.actor='system:planner' AND t.kind IN ('collect_tikhub','build_topics','generate_text','audit_text','publish_inventory','sync_postbox','reconcile')));
COMMIT;
