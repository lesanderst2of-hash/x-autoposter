CREATE TABLE IF NOT EXISTS analytics_meta(version INTEGER PRIMARY KEY CHECK(version=1));
INSERT INTO analytics_meta(version) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS analytics_posts(
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL, buffer_id TEXT,
 x_id TEXT, published_at TEXT NOT NULL, text TEXT NOT NULL, text_hash TEXT NOT NULL,
 content_type TEXT NOT NULL, topic TEXT NOT NULL, sources_json TEXT NOT NULL,
 copy_version TEXT NOT NULL, label_basis TEXT NOT NULL, strategy_id TEXT,
 identity_basis TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(account_id,x_id), UNIQUE(account_id,buffer_id));
CREATE TABLE IF NOT EXISTS analytics_snapshots(
 id TEXT PRIMARY KEY, post_id TEXT NOT NULL REFERENCES analytics_posts(id),
 provider TEXT NOT NULL, observed_at TEXT NOT NULL, source_updated_at TEXT NOT NULL,
 metrics_json TEXT NOT NULL, payload_hash TEXT NOT NULL,
 UNIQUE(post_id,provider,source_updated_at));
CREATE INDEX IF NOT EXISTS analytics_snapshot_time ON analytics_snapshots(post_id,source_updated_at);
CREATE TABLE IF NOT EXISTS analytics_checkpoints(
 post_id TEXT NOT NULL REFERENCES analytics_posts(id), provider TEXT NOT NULL,
 age_hours INTEGER NOT NULL CHECK(age_hours IN (24,72,168)),
 due_at TEXT NOT NULL, deadline TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('pending','reserved','waiting','complete','missed','stopped')),
 operation_id TEXT, snapshot_id TEXT REFERENCES analytics_snapshots(id),
 PRIMARY KEY(post_id,provider,age_hours));
CREATE TABLE IF NOT EXISTS analytics_operations(
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL, provider TEXT NOT NULL,
 kind TEXT NOT NULL, created_at TEXT NOT NULL, finished_at TEXT,
 status TEXT NOT NULL, reserved_usd DOUBLE PRECISION NOT NULL CHECK(reserved_usd>=0),
 actual_usd DOUBLE PRECISION, error_code TEXT, evidence TEXT);
CREATE INDEX IF NOT EXISTS analytics_operation_time ON analytics_operations(account_id,provider,created_at);
CREATE TABLE IF NOT EXISTS analytics_account_days(
 account_id TEXT NOT NULL, provider TEXT NOT NULL, day TEXT NOT NULL,
 observed_at TEXT NOT NULL, metrics_json TEXT NOT NULL, payload_hash TEXT NOT NULL,
 PRIMARY KEY(account_id,provider,day));
CREATE TABLE IF NOT EXISTS analytics_reports(
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL, week_start TEXT NOT NULL,
 created_at TEXT NOT NULL, report_json TEXT NOT NULL, report_hash TEXT NOT NULL,
 ai_status TEXT NOT NULL, ai_json TEXT, operation_id TEXT REFERENCES analytics_operations(id),
 UNIQUE(account_id,week_start,report_hash));
CREATE TABLE IF NOT EXISTS analytics_strategies(
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL, parent_id TEXT,
 report_id TEXT REFERENCES analytics_reports(id), created_at TEXT NOT NULL,
 proposal_json TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('proposed','approved','revoked')),
 approved_at TEXT, approval_ref TEXT, expires_at TEXT);
CREATE TABLE IF NOT EXISTS analytics_strategy_events(
 id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL REFERENCES analytics_strategies(id),
 created_at TEXT NOT NULL, action TEXT NOT NULL, approval_ref TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS analytics_post_labels(
 id TEXT PRIMARY KEY, post_id TEXT NOT NULL REFERENCES analytics_posts(id),
 created_at TEXT NOT NULL, content_type TEXT NOT NULL, topic TEXT NOT NULL,
 label_basis TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS analytics_label_time ON analytics_post_labels(post_id,created_at);
