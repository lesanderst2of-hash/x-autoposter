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
