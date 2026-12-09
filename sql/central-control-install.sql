-- Explicit reviewed installation only. Never invoked by application startup.
-- Install as a schema owner; application role memberships are granted separately.
-- No credential, publisher-table or external-service privileges are granted here.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
CREATE SCHEMA IF NOT EXISTS xcontrol;
REVOKE ALL ON SCHEMA xcontrol FROM PUBLIC;
DO $roles$ BEGIN
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='xcontrol_reader') THEN CREATE ROLE xcontrol_reader NOLOGIN; END IF;
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='xcontrol_operator') THEN CREATE ROLE xcontrol_operator NOLOGIN; END IF;
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='xcontrol_worker') THEN CREATE ROLE xcontrol_worker NOLOGIN; END IF;
 IF EXISTS (SELECT FROM pg_roles WHERE rolname IN ('xcontrol_reader','xcontrol_operator','xcontrol_worker')
             AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) THEN
  RAISE EXCEPTION 'Existing central role privileges require manual review';
 END IF;
 IF EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member
             WHERE r.rolname IN ('xcontrol_reader','xcontrol_operator','xcontrol_worker')) THEN
  RAISE EXCEPTION 'Existing central role inheritance requires manual review';
 END IF;
 IF EXISTS (SELECT FROM pg_roles a CROSS JOIN pg_roles r
             WHERE a.rolname IN ('anon','authenticated')
               AND r.rolname IN ('xcontrol_reader','xcontrol_operator','xcontrol_worker')
               AND pg_has_role(a.oid,r.oid,'MEMBER')) THEN
  RAISE EXCEPTION 'Public API roles must not inherit central roles';
 END IF;
END $roles$;
SET LOCAL search_path TO xcontrol,pg_catalog;
-- Existing M1 installations are upgraded explicitly in this transaction.
DO $upgrade$ DECLARE item RECORD; BEGIN
 IF to_regclass('xcontrol.central_control') IS NOT NULL THEN
  ALTER TABLE central_control NO FORCE ROW LEVEL SECURITY;
 END IF;
 IF to_regclass('xcontrol.central_config') IS NOT NULL THEN
  ALTER TABLE central_config NO FORCE ROW LEVEL SECURITY;
 END IF;
 IF to_regclass('xcontrol.central_config_versions') IS NOT NULL THEN
  ALTER TABLE central_config_versions NO FORCE ROW LEVEL SECURITY;
 END IF;
 IF to_regclass('xcontrol.central_switches') IS NOT NULL THEN
  ALTER TABLE central_switches NO FORCE ROW LEVEL SECURITY;
 END IF;
 IF to_regclass('xcontrol.central_modules') IS NOT NULL THEN
  ALTER TABLE central_modules ADD COLUMN IF NOT EXISTS details_json TEXT NOT NULL DEFAULT '{}';
 END IF;
 IF to_regclass('xcontrol.central_tasks') IS NOT NULL THEN
  ALTER TABLE central_tasks ADD COLUMN IF NOT EXISTS payload_json TEXT NOT NULL DEFAULT '{}';
  ALTER TABLE central_tasks ADD COLUMN IF NOT EXISTS actor TEXT NOT NULL DEFAULT 'owner:legacy';
  ALTER TABLE central_tasks ADD COLUMN IF NOT EXISTS config_version INTEGER;
  ALTER TABLE central_tasks ADD COLUMN IF NOT EXISTS max_attempts INTEGER NOT NULL DEFAULT 3;
  ALTER TABLE central_tasks ADD COLUMN IF NOT EXISTS available_at TEXT NOT NULL DEFAULT '1970-01-01T00:00:00.000Z';
  ALTER TABLE central_tasks ADD COLUMN IF NOT EXISTS cancel_requested INTEGER NOT NULL DEFAULT 0;
 END IF;
 -- Replace only the old allow-list checks; preserve lease and status/result invariants.
 FOR item IN SELECT conname,conrelid::regclass AS tab FROM pg_constraint
  WHERE conrelid IN (to_regclass('xcontrol.central_operations'),to_regclass('xcontrol.central_tasks'),
                    to_regclass('xcontrol.central_events'),to_regclass('xcontrol.central_modules'))
  AND contype='c' AND (conname IN ('central_operations_kind_check','central_tasks_kind_check',
      'central_tasks_status_check','central_tasks_check1','central_events_code_check',
      'central_modules_module_check','central_modules_error_code_check')) LOOP
  EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',item.tab,item.conname);
 END LOOP;
END $upgrade$;
-- Explicit local fixture schema. Production uses sql/central-control-install.sql.
-- UTC timestamps are canonical ISO strings. Private editing content is bounded;
-- credentials and raw transport logs are never task/configuration payloads.
CREATE TABLE IF NOT EXISTS central_control (
 id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL CHECK(revision>=1),
 desired_paused INTEGER NOT NULL CHECK(desired_paused IN (0,1)), updated_at TEXT NOT NULL,
 observed_revision INTEGER, observed_paused INTEGER CHECK(observed_paused IN (0,1)), observed_at TEXT,
 event_seq INTEGER NOT NULL DEFAULT 0 CHECK(event_seq>=0),
 CHECK((observed_revision IS NULL AND observed_paused IS NULL AND observed_at IS NULL)
    OR (observed_revision IS NOT NULL AND observed_revision>=1 AND observed_revision<=revision AND observed_paused IS NOT NULL AND observed_at IS NOT NULL))
);
INSERT INTO central_control(id,revision,desired_paused,updated_at,event_seq)
 VALUES(1,1,1,'1970-01-01T00:00:00.000Z',0) ON CONFLICT(id) DO NOTHING;
CREATE TABLE IF NOT EXISTS central_operations (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('set_publication','enqueue_diagnostic','cancel_task','set_switch','enqueue_task','retry_task','set_config','request_cancel')),
 request_hash TEXT NOT NULL CHECK(length(request_hash)=64), response_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS central_tasks (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('diagnostic_snapshot','collect_tikhub','build_topics','generate_text','audit_text','generate_image','approve_draft','publish_inventory','reconcile','apply_config','connection_test','service_action','backup','verify_backup','edit_draft','freeze_draft','cancel_local','host_media','review_image','edit_topic','merge_topics','split_topic','block_source','set_runtime_pause','edit_remote','cancel_remote','credential_change','release_preflight','deploy_release','rollback_release','sync_postbox','approve_postbox','reject_postbox','publish_now','publish_studio')),
 status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','cancelled','uncertain')),
 revision INTEGER NOT NULL CHECK(revision>=1), attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt>=0),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 lease_token TEXT, lease_expires_at TEXT, error_code TEXT, result_json TEXT,
 payload_json TEXT NOT NULL DEFAULT '{}', actor TEXT NOT NULL DEFAULT 'owner:legacy',
 config_version INTEGER, max_attempts INTEGER NOT NULL DEFAULT 3 CHECK(max_attempts BETWEEN 1 AND 10),
 available_at TEXT NOT NULL DEFAULT '1970-01-01T00:00:00.000Z',
 cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
 CHECK((status='running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    OR (status<>'running' AND lease_token IS NULL AND lease_expires_at IS NULL)),
 CHECK((status='succeeded' AND result_json IS NOT NULL AND error_code IS NULL)
    OR (status IN ('failed','uncertain') AND result_json IS NULL AND error_code IS NOT NULL)
    OR (status='cancelled' AND result_json IS NULL AND error_code IS NOT NULL AND error_code='task_cancelled')
    OR (status IN ('queued','running') AND result_json IS NULL AND error_code IS NULL))
);
CREATE INDEX IF NOT EXISTS central_tasks_queue ON central_tasks(status,created_at,id);
CREATE INDEX IF NOT EXISTS central_tasks_lease ON central_tasks(status,lease_expires_at);
CREATE TABLE IF NOT EXISTS central_events (
 seq INTEGER PRIMARY KEY CHECK(seq>=1),
 code TEXT NOT NULL CHECK(code IN ('control_requested','publication_observed','diagnostic_queued','task_claimed',
  'task_renewed','task_succeeded','task_failed','task_cancelled','task_recovered','module_observed',
  'switch_requested','switch_observed','task_queued','task_uncertain','task_retry','config_requested',
  'config_applied','budget_reserved','budget_settled','task_cancel_requested')),
 target_id TEXT, revision INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS central_modules (
 module TEXT PRIMARY KEY,
 observed_at TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('ok','error')),
 error_code TEXT, details_json TEXT NOT NULL DEFAULT '{}',
 CHECK((status='ok' AND error_code IS NULL) OR (status='error' AND error_code IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS central_switches (
 module TEXT PRIMARY KEY, revision INTEGER NOT NULL CHECK(revision>=1),
 desired_paused INTEGER NOT NULL CHECK(desired_paused IN (0,1)), updated_at TEXT NOT NULL,
 observed_revision INTEGER, observed_paused INTEGER CHECK(observed_paused IN (0,1)), observed_at TEXT
);
INSERT INTO central_switches(module,revision,desired_paused,updated_at)
 VALUES('global',1,1,'1970-01-01T00:00:00.000Z') ON CONFLICT(module) DO NOTHING;
CREATE TABLE IF NOT EXISTS central_config (
 id INTEGER PRIMARY KEY CHECK(id=1), desired_version INTEGER NOT NULL CHECK(desired_version>=1),
 desired_json TEXT NOT NULL, updated_at TEXT NOT NULL,
 applied_version INTEGER NOT NULL DEFAULT 0 CHECK(applied_version>=0 AND applied_version<=desired_version),
 applied_json TEXT, applied_at TEXT,
 CHECK((applied_version=0 AND applied_json IS NULL AND applied_at IS NULL)
 OR (applied_version>0 AND applied_json IS NOT NULL AND applied_at IS NOT NULL))
);
INSERT INTO central_config(id,desired_version,desired_json,updated_at)
 VALUES(1,1,'{}','1970-01-01T00:00:00.000Z') ON CONFLICT(id) DO NOTHING;
-- Only actual surviving snapshots can bootstrap an upgraded installation.
-- Missing intermediate versions are deliberately not reconstructed.
CREATE TABLE IF NOT EXISTS central_config_versions (
 version INTEGER PRIMARY KEY CHECK(version BETWEEN 1 AND 2147483647),
 config_json TEXT NOT NULL CHECK(length(config_json)<=32768), created_at TEXT NOT NULL,
 actor TEXT NOT NULL CHECK(length(actor) BETWEEN 1 AND 128),
 operation_id TEXT UNIQUE REFERENCES central_operations(id),
 restored_from INTEGER REFERENCES central_config_versions(version),
 CHECK(restored_from IS NULL OR restored_from<version),
 CHECK((operation_id IS NULL AND actor='system:bootstrap' AND restored_from IS NULL)
    OR (operation_id IS NOT NULL AND actor<>'system:bootstrap'))
);
INSERT INTO central_config_versions(version,config_json,created_at,actor)
 SELECT desired_version,desired_json,updated_at,'system:bootstrap' FROM central_config WHERE id=1
 ON CONFLICT(version) DO NOTHING;
INSERT INTO central_config_versions(version,config_json,created_at,actor)
 SELECT applied_version,applied_json,applied_at,'system:bootstrap' FROM central_config WHERE id=1 AND applied_version>0
 ON CONFLICT(version) DO NOTHING;
CREATE TABLE IF NOT EXISTS central_audit (
 operation_id TEXT PRIMARY KEY, actor TEXT NOT NULL, kind TEXT NOT NULL,
 target_id TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS central_budget (
 id TEXT PRIMARY KEY, provider TEXT NOT NULL, period TEXT NOT NULL, amount_micros BIGINT NOT NULL CHECK(amount_micros>=0),
 actual_micros BIGINT CHECK(actual_micros>=0), state TEXT NOT NULL CHECK(state IN ('reserved','settled','uncertain')),
 task_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 CHECK((state='settled' AND actual_micros IS NOT NULL) OR (state IN ('reserved','uncertain') AND actual_micros IS NULL))
);
CREATE INDEX IF NOT EXISTS central_budget_period ON central_budget(period,provider,state);

CREATE TABLE IF NOT EXISTS central_owner_approvals (
 task_id TEXT PRIMARY KEY REFERENCES central_tasks(id),
 operation_id TEXT NOT NULL UNIQUE REFERENCES central_operations(id),
 draft_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=1), actor TEXT NOT NULL,
 account_id TEXT NOT NULL, channel_id TEXT NOT NULL, created_at TEXT NOT NULL
);

DO $config_history$ BEGIN
 IF EXISTS(SELECT FROM central_config c JOIN central_config_versions h ON h.version=c.desired_version
    WHERE h.config_json::jsonb<>c.desired_json::jsonb)
 OR EXISTS(SELECT FROM central_config c JOIN central_config_versions h ON h.version=c.applied_version
    WHERE c.applied_version>0 AND h.config_json::jsonb<>c.applied_json::jsonb) THEN
  RAISE EXCEPTION 'central_configuration_invalid';
 END IF;
END $config_history$;

DO $checks$ BEGIN
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='xcontrol.central_operations'::regclass AND conname='central_operations_kind_check') THEN
  ALTER TABLE central_operations ADD CONSTRAINT central_operations_kind_check CHECK (kind IN ('set_publication','enqueue_diagnostic','cancel_task','set_switch','enqueue_task','retry_task','set_config','request_cancel'));
 END IF;
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='xcontrol.central_tasks'::regclass AND conname='central_tasks_kind_check') THEN
  ALTER TABLE central_tasks ADD CONSTRAINT central_tasks_kind_check CHECK (kind IN ('diagnostic_snapshot','collect_tikhub','build_topics','generate_text','audit_text','generate_image','approve_draft','publish_inventory','reconcile','apply_config','connection_test','service_action','backup','verify_backup','edit_draft','freeze_draft','cancel_local','host_media','review_image','edit_topic','merge_topics','split_topic','block_source','set_runtime_pause','edit_remote','cancel_remote','credential_change','release_preflight','deploy_release','rollback_release','sync_postbox','approve_postbox','reject_postbox','publish_now','publish_studio'));
 END IF;
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='xcontrol.central_tasks'::regclass AND conname='central_tasks_status_check') THEN
  ALTER TABLE central_tasks ADD CONSTRAINT central_tasks_status_check CHECK (status IN ('queued','running','succeeded','failed','cancelled','uncertain'));
 END IF;
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='xcontrol.central_tasks'::regclass AND conname='central_tasks_check1') THEN
  ALTER TABLE central_tasks ADD CONSTRAINT central_tasks_check1 CHECK ((status='succeeded' AND result_json IS NOT NULL AND error_code IS NULL) OR (status IN ('failed','uncertain') AND result_json IS NULL AND error_code IS NOT NULL) OR (status='cancelled' AND result_json IS NULL AND error_code='task_cancelled') OR (status IN ('queued','running') AND result_json IS NULL AND error_code IS NULL));
 END IF;
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='xcontrol.central_events'::regclass AND conname='central_events_code_check') THEN
  ALTER TABLE central_events ADD CONSTRAINT central_events_code_check CHECK (code IN ('control_requested','publication_observed','diagnostic_queued','task_claimed','task_renewed','task_succeeded','task_failed','task_cancelled','task_recovered','module_observed','switch_requested','switch_observed','task_queued','task_uncertain','task_retry','config_requested','config_applied','budget_reserved','budget_settled','task_cancel_requested'));
 END IF;
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='xcontrol.central_tasks'::regclass AND conname='central_tasks_max_attempts_check') THEN
  ALTER TABLE central_tasks ADD CONSTRAINT central_tasks_max_attempts_check CHECK(max_attempts BETWEEN 1 AND 10);
 END IF;
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='xcontrol.central_tasks'::regclass AND conname='central_tasks_cancel_requested_check') THEN
  ALTER TABLE central_tasks ADD CONSTRAINT central_tasks_cancel_requested_check CHECK(cancel_requested IN (0,1));
 END IF;
END $checks$;
REVOKE ALL ON central_control,central_operations,central_tasks,central_events,central_modules,central_switches,central_config,central_config_versions,central_audit,central_budget,central_owner_approvals FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker;
DO $columns$ DECLARE item RECORD; role_name TEXT; BEGIN
 FOR item IN SELECT c.relname,string_agg(quote_ident(a.attname),',' ORDER BY a.attnum) AS columns
  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
  WHERE n.nspname='xcontrol' AND c.relname IN ('central_control','central_operations','central_tasks','central_events','central_modules','central_switches','central_config','central_config_versions','central_audit','central_budget','central_owner_approvals') GROUP BY c.relname LOOP
  EXECUTE format('REVOKE ALL (%s) ON %I FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker',item.columns,item.relname);
  FOR role_name IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL ON %I FROM %I',item.relname,role_name);
   EXECUTE format('REVOKE ALL (%s) ON %I FROM %I',item.columns,item.relname,role_name);
  END LOOP;
 END LOOP;
 FOR role_name IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
  EXECUTE format('REVOKE ALL ON SCHEMA xcontrol FROM %I',role_name);
 END LOOP;
END $columns$;
GRANT USAGE ON SCHEMA xcontrol TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_control,central_operations,central_events,central_modules,central_switches,central_config,central_config_versions,central_audit,central_budget TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT(id,kind,status,revision,attempt,created_at,updated_at,error_code,result_json,payload_json,actor,config_version,max_attempts,available_at,cancel_requested) ON central_tasks TO xcontrol_reader,xcontrol_operator;
GRANT SELECT ON central_tasks TO xcontrol_worker;
GRANT SELECT ON central_owner_approvals TO xcontrol_operator,xcontrol_worker;
GRANT UPDATE(revision,desired_paused,updated_at,event_seq) ON central_control TO xcontrol_operator;
GRANT UPDATE(observed_revision,observed_paused,observed_at,event_seq) ON central_control TO xcontrol_worker;
GRANT INSERT ON central_operations,central_tasks,central_audit,central_owner_approvals,central_config_versions TO xcontrol_operator;
GRANT INSERT ON central_operations,central_tasks,central_audit TO xcontrol_worker;
GRANT UPDATE(status,revision,updated_at,error_code,cancel_requested) ON central_tasks TO xcontrol_operator;
GRANT UPDATE(status,revision,attempt,updated_at,lease_token,lease_expires_at,error_code,result_json,available_at) ON central_tasks TO xcontrol_worker;
GRANT INSERT ON central_events TO xcontrol_operator,xcontrol_worker;
GRANT INSERT,UPDATE ON central_modules TO xcontrol_worker;
GRANT INSERT(module,revision,desired_paused,updated_at),UPDATE(revision,desired_paused,updated_at) ON central_switches TO xcontrol_operator;
GRANT UPDATE(observed_revision,observed_paused,observed_at) ON central_switches TO xcontrol_worker;
GRANT UPDATE(desired_version,desired_json,updated_at) ON central_config TO xcontrol_operator;
GRANT UPDATE(applied_version,applied_json,applied_at) ON central_config TO xcontrol_worker;
GRANT INSERT ON central_budget TO xcontrol_worker;
GRANT UPDATE(actual_micros,state,updated_at) ON central_budget TO xcontrol_worker;
ALTER TABLE central_control ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_control FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_control_read ON central_control;
CREATE POLICY central_control_read ON central_control FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
ALTER TABLE central_operations ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_operations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_operations_read ON central_operations;
CREATE POLICY central_operations_read ON central_operations FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
ALTER TABLE central_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_tasks FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_tasks_read ON central_tasks;
CREATE POLICY central_tasks_read ON central_tasks FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
ALTER TABLE central_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_events_read ON central_events;
CREATE POLICY central_events_read ON central_events FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
ALTER TABLE central_modules ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_modules FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_modules_read ON central_modules;
CREATE POLICY central_modules_read ON central_modules FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
ALTER TABLE central_switches ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_switches FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_switches_read ON central_switches;
CREATE POLICY central_switches_read ON central_switches FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
ALTER TABLE central_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_config FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_config_read ON central_config;
CREATE POLICY central_config_read ON central_config FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
-- Immutable version history: executors can consume it, only owner commands append.
ALTER TABLE central_config_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_config_versions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_config_versions_read ON central_config_versions;
CREATE POLICY central_config_versions_read ON central_config_versions FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_config_versions_insert ON central_config_versions;
CREATE POLICY central_config_versions_insert ON central_config_versions FOR INSERT TO xcontrol_operator WITH CHECK (
 operation_id IS NOT NULL AND actor NOT IN ('system:bootstrap','system:planner')
 AND EXISTS(SELECT FROM central_config c WHERE c.id=1 AND c.desired_version=central_config_versions.version
  AND c.updated_at=central_config_versions.created_at AND c.desired_json::jsonb=central_config_versions.config_json::jsonb)
 AND EXISTS(SELECT FROM central_operations o JOIN central_audit a ON a.operation_id=o.id
  WHERE o.id=central_config_versions.operation_id AND o.kind='set_config' AND a.kind='set_config'
   AND a.actor=central_config_versions.actor AND a.created_at=central_config_versions.created_at
   AND o.created_at=central_config_versions.created_at
   AND o.response_json::jsonb=jsonb_build_object('operation_id',o.id,'kind','set_config','accepted',true,
       'desired_version',central_config_versions.version,'status','pending'))
);
ALTER TABLE central_audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_audit FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_audit_read ON central_audit;
CREATE POLICY central_audit_read ON central_audit FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
ALTER TABLE central_budget ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_budget FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_budget_read ON central_budget;
CREATE POLICY central_budget_read ON central_budget FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_control_operator_update ON central_control;
CREATE POLICY central_control_operator_update ON central_control FOR UPDATE TO xcontrol_operator USING (id=1) WITH CHECK (id=1);
DROP POLICY IF EXISTS central_control_worker_update ON central_control;
CREATE POLICY central_control_worker_update ON central_control FOR UPDATE TO xcontrol_worker USING (id=1) WITH CHECK (id=1);
DROP POLICY IF EXISTS central_operations_operator_insert ON central_operations;
CREATE POLICY central_operations_operator_insert ON central_operations FOR INSERT TO xcontrol_operator WITH CHECK (true);
DROP POLICY IF EXISTS central_tasks_operator_insert ON central_tasks;
CREATE POLICY central_tasks_operator_insert ON central_tasks FOR INSERT TO xcontrol_operator WITH CHECK (status='queued' AND revision=1 AND attempt=0 AND lease_token IS NULL AND lease_expires_at IS NULL AND result_json IS NULL AND error_code IS NULL);
DROP POLICY IF EXISTS central_tasks_operator_update ON central_tasks;
CREATE POLICY central_tasks_operator_update ON central_tasks FOR UPDATE TO xcontrol_operator USING (status='queued') WITH CHECK (status='cancelled' AND error_code='task_cancelled' AND lease_token IS NULL AND lease_expires_at IS NULL AND result_json IS NULL);
DROP POLICY IF EXISTS central_tasks_worker_update ON central_tasks;
CREATE POLICY central_tasks_worker_update ON central_tasks FOR UPDATE TO xcontrol_worker USING (status IN ('queued','running')) WITH CHECK (status IN ('queued','running','succeeded','failed','uncertain','cancelled'));
DROP POLICY IF EXISTS central_events_operator_insert ON central_events;
CREATE POLICY central_events_operator_insert ON central_events FOR INSERT TO xcontrol_operator WITH CHECK (code IN ('control_requested','diagnostic_queued','task_cancelled','switch_requested','task_queued','config_requested','task_cancel_requested'));
DROP POLICY IF EXISTS central_events_worker_insert ON central_events;
CREATE POLICY central_events_worker_insert ON central_events FOR INSERT TO xcontrol_worker WITH CHECK (code IN ('publication_observed','task_claimed','task_renewed','task_succeeded','task_failed','task_recovered','module_observed','switch_observed','task_uncertain','task_retry','config_applied','budget_reserved','budget_settled','task_cancelled'));
DROP POLICY IF EXISTS central_modules_worker_insert ON central_modules;
CREATE POLICY central_modules_worker_insert ON central_modules FOR INSERT TO xcontrol_worker WITH CHECK (true);
DROP POLICY IF EXISTS central_modules_worker_update ON central_modules;
CREATE POLICY central_modules_worker_update ON central_modules FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS central_switches_operator_insert ON central_switches;
CREATE POLICY central_switches_operator_insert ON central_switches FOR INSERT TO xcontrol_operator WITH CHECK (observed_revision IS NULL AND observed_paused IS NULL AND observed_at IS NULL);
DROP POLICY IF EXISTS central_switches_operator_update ON central_switches;
CREATE POLICY central_switches_operator_update ON central_switches FOR UPDATE TO xcontrol_operator USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS central_switches_worker_update ON central_switches;
CREATE POLICY central_switches_worker_update ON central_switches FOR UPDATE TO xcontrol_worker USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS central_config_operator_update ON central_config;
CREATE POLICY central_config_operator_update ON central_config FOR UPDATE TO xcontrol_operator USING (id=1) WITH CHECK (id=1);
DROP POLICY IF EXISTS central_config_worker_update ON central_config;
CREATE POLICY central_config_worker_update ON central_config FOR UPDATE TO xcontrol_worker USING (id=1) WITH CHECK (id=1);
DROP POLICY IF EXISTS central_audit_operator_insert ON central_audit;
CREATE POLICY central_audit_operator_insert ON central_audit FOR INSERT TO xcontrol_operator WITH CHECK (true);
DROP POLICY IF EXISTS central_budget_worker_insert ON central_budget;
CREATE POLICY central_budget_worker_insert ON central_budget FOR INSERT TO xcontrol_worker WITH CHECK (state='reserved' AND actual_micros IS NULL);
DROP POLICY IF EXISTS central_budget_worker_update ON central_budget;
CREATE POLICY central_budget_worker_update ON central_budget FOR UPDATE TO xcontrol_worker USING (state IN ('reserved','uncertain')) WITH CHECK (state IN ('settled','uncertain'));

-- Only the owner-facing role can attest human approval. Execution cannot forge it.
ALTER TABLE central_owner_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_owner_approvals FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_owner_approvals_read ON central_owner_approvals;
CREATE POLICY central_owner_approvals_read ON central_owner_approvals FOR SELECT TO xcontrol_operator,xcontrol_worker USING (true);
DROP POLICY IF EXISTS central_owner_approvals_insert ON central_owner_approvals;
CREATE POLICY central_owner_approvals_insert ON central_owner_approvals FOR INSERT TO xcontrol_operator WITH CHECK (
 actor<>'system:planner' AND EXISTS(SELECT FROM central_tasks t WHERE t.id=task_id AND t.kind='approve_draft'
  AND t.actor=central_owner_approvals.actor AND t.status='queued'
  AND t.payload_json::jsonb->>'draft_id'=central_owner_approvals.draft_id
  AND (t.payload_json::jsonb->>'expected_revision')::integer=central_owner_approvals.revision
  AND t.payload_json::jsonb->>'account_id'=central_owner_approvals.account_id
  AND t.payload_json::jsonb->>'channel_id'=central_owner_approvals.channel_id)
 AND EXISTS(SELECT FROM central_operations o WHERE o.id=operation_id AND o.kind='enqueue_task'
  AND o.response_json::jsonb->>'task_id'=task_id));
DROP POLICY IF EXISTS central_tasks_planner_insert ON central_tasks;
CREATE POLICY central_tasks_planner_insert ON central_tasks FOR INSERT TO xcontrol_worker WITH CHECK (
 actor='system:planner' AND kind IN ('collect_tikhub','build_topics','generate_text','audit_text','publish_inventory') AND status='queued' AND revision=1 AND attempt=0
 AND lease_token IS NULL AND lease_expires_at IS NULL AND result_json IS NULL AND error_code IS NULL);
DROP POLICY IF EXISTS central_operations_planner_insert ON central_operations;
CREATE POLICY central_operations_planner_insert ON central_operations FOR INSERT TO xcontrol_worker WITH CHECK (
 kind='enqueue_task' AND response_json::jsonb->>'kind'='enqueue_task'
 AND EXISTS(SELECT FROM central_tasks t WHERE t.id=central_operations.response_json::jsonb->>'task_id'
  AND t.actor='system:planner' AND t.kind IN ('collect_tikhub','build_topics','generate_text','audit_text','publish_inventory')));
DROP POLICY IF EXISTS central_audit_planner_insert ON central_audit;
CREATE POLICY central_audit_planner_insert ON central_audit FOR INSERT TO xcontrol_worker WITH CHECK (
 actor='system:planner' AND kind IN ('collect_tikhub','build_topics','generate_text','audit_text','publish_inventory')
 AND EXISTS(SELECT FROM central_tasks t WHERE t.id=target_id AND t.actor='system:planner' AND t.kind=central_audit.kind));
DROP POLICY IF EXISTS central_events_planner_insert ON central_events;
CREATE POLICY central_events_planner_insert ON central_events FOR INSERT TO xcontrol_worker WITH CHECK (
 code='task_queued' AND EXISTS(SELECT FROM central_tasks t WHERE t.id=target_id
  AND t.actor='system:planner' AND t.kind IN ('collect_tikhub','build_topics','generate_text','audit_text','publish_inventory')));
DROP POLICY IF EXISTS central_tasks_operator_cancel_request ON central_tasks;
CREATE POLICY central_tasks_operator_cancel_request ON central_tasks FOR UPDATE TO xcontrol_operator
 USING (status='running') WITH CHECK (status='running' AND cancel_requested=1);
COMMIT;
