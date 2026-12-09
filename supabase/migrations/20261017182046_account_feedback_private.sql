-- Review and run explicitly; never part of application startup.
-- No changes to xautoposter/xdiscovery, no login credentials or app memberships.
BEGIN;
SELECT pg_advisory_xact_lock(739102453);
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='xanalytics')
     OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='xanalytics')
  THEN RAISE EXCEPTION 'xanalytics already has objects; use a separately reviewed upgrade'; END IF;
END $$;
CREATE SCHEMA IF NOT EXISTS xanalytics;
REVOKE ALL ON SCHEMA xanalytics FROM PUBLIC, anon, authenticated;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN ('xanalytics_read','xanalytics_write'))
  THEN RAISE EXCEPTION 'xanalytics role already exists; review existing attributes and memberships'; END IF;
  CREATE ROLE xanalytics_read NOLOGIN NOSUPERUSER NOBYPASSRLS;
  CREATE ROLE xanalytics_write NOLOGIN NOSUPERUSER NOBYPASSRLS;
END $$;
GRANT xanalytics_read TO xanalytics_write;
GRANT USAGE ON SCHEMA xanalytics TO xanalytics_read,xanalytics_write;
SET LOCAL search_path TO xanalytics,pg_catalog;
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
ALTER TABLE analytics_meta ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_meta FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_meta FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_meta TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_meta FOR SELECT TO xanalytics_read USING (true);
ALTER TABLE analytics_posts ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_posts FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_posts FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_posts TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_posts FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_posts TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_posts FOR INSERT TO xanalytics_write WITH CHECK (true);
ALTER TABLE analytics_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_snapshots FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_snapshots FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_snapshots TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_snapshots FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_snapshots TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_snapshots FOR INSERT TO xanalytics_write WITH CHECK (true);
ALTER TABLE analytics_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_checkpoints FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_checkpoints FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_checkpoints TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_checkpoints FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_checkpoints TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_checkpoints FOR INSERT TO xanalytics_write WITH CHECK (true);
GRANT UPDATE ON analytics_checkpoints TO xanalytics_write;
CREATE POLICY analytics_update ON analytics_checkpoints FOR UPDATE TO xanalytics_write USING (true) WITH CHECK (true);
ALTER TABLE analytics_operations ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_operations FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_operations FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_operations TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_operations FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_operations TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_operations FOR INSERT TO xanalytics_write WITH CHECK (true);
GRANT UPDATE ON analytics_operations TO xanalytics_write;
CREATE POLICY analytics_update ON analytics_operations FOR UPDATE TO xanalytics_write USING (true) WITH CHECK (true);
ALTER TABLE analytics_account_days ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_account_days FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_account_days FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_account_days TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_account_days FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_account_days TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_account_days FOR INSERT TO xanalytics_write WITH CHECK (true);
ALTER TABLE analytics_reports ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_reports FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_reports FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_reports TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_reports FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_reports TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_reports FOR INSERT TO xanalytics_write WITH CHECK (true);
GRANT UPDATE ON analytics_reports TO xanalytics_write;
CREATE POLICY analytics_update ON analytics_reports FOR UPDATE TO xanalytics_write USING (true) WITH CHECK (true);
ALTER TABLE analytics_strategies ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_strategies FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_strategies FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_strategies TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_strategies FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_strategies TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_strategies FOR INSERT TO xanalytics_write WITH CHECK (true);
GRANT UPDATE ON analytics_strategies TO xanalytics_write;
CREATE POLICY analytics_update ON analytics_strategies FOR UPDATE TO xanalytics_write USING (true) WITH CHECK (true);
ALTER TABLE analytics_strategy_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_strategy_events FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_strategy_events FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_strategy_events TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_strategy_events FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_strategy_events TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_strategy_events FOR INSERT TO xanalytics_write WITH CHECK (true);
ALTER TABLE analytics_post_labels ENABLE ROW LEVEL SECURITY;
ALTER TABLE analytics_post_labels FORCE ROW LEVEL SECURITY;
REVOKE ALL ON analytics_post_labels FROM PUBLIC,anon,authenticated;
GRANT SELECT ON analytics_post_labels TO xanalytics_read;
CREATE POLICY analytics_read ON analytics_post_labels FOR SELECT TO xanalytics_read USING (true);
GRANT INSERT ON analytics_post_labels TO xanalytics_write;
CREATE POLICY analytics_insert ON analytics_post_labels FOR INSERT TO xanalytics_write WITH CHECK (true);
GRANT UPDATE(x_id,identity_basis) ON analytics_posts TO xanalytics_write;
CREATE POLICY analytics_identity_update ON analytics_posts FOR UPDATE TO xanalytics_write USING (true) WITH CHECK (true);
COMMIT;
