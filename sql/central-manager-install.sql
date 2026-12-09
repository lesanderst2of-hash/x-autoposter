-- Explicit installation after central-control-install.sql. Read-only root broker
-- proof role; memberships and a dedicated NOINHERIT LOGIN are installed separately.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
DO $roles$ BEGIN
 IF to_regclass('xcontrol.central_tasks') IS NULL THEN RAISE EXCEPTION 'Install central control first'; END IF;
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='xcontrol_manager') THEN
  CREATE ROLE xcontrol_manager NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
 END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='xcontrol_manager'
  AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication))
  OR EXISTS(SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member WHERE r.rolname='xcontrol_manager')
  OR EXISTS(SELECT FROM pg_roles r WHERE r.rolname IN ('anon','authenticated','xcontrol_worker','xcontrol_operator')
    AND pg_has_role(r.oid,'xcontrol_manager','MEMBER'))
  OR EXISTS(SELECT FROM pg_class c JOIN pg_roles r ON r.oid=c.relowner WHERE r.rolname='xcontrol_manager')
  OR EXISTS(SELECT FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner WHERE r.rolname='xcontrol_manager')
  OR EXISTS(SELECT FROM pg_database d JOIN pg_roles r ON r.oid=d.datdba WHERE r.rolname='xcontrol_manager') THEN
  RAISE EXCEPTION 'Existing manager role requires independent privilege review';
 END IF;
END $roles$;
REVOKE ALL ON SCHEMA xcontrol FROM xcontrol_manager;
GRANT USAGE ON SCHEMA xcontrol TO xcontrol_manager;
SET LOCAL search_path TO xcontrol,pg_catalog;
DO $acl$ DECLARE t record; c text; n text; BEGIN
 -- Reset only this broker role's historical direct privileges. Other legacy
 -- roles and their grants are untouched; column ACLs are cleared explicitly.
 FOR n IN SELECT nspname FROM pg_namespace WHERE nspname!~'^pg_' AND nspname<>'information_schema' LOOP
  EXECUTE format('REVOKE ALL ON SCHEMA %I FROM xcontrol_manager',n);
 END LOOP;
 FOR t IN SELECT c.oid,n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema' AND c.relkind IN ('r','p','v','m','f') LOOP
  EXECUTE format('REVOKE ALL ON %I.%I FROM xcontrol_manager',t.nspname,t.relname);
  FOR c IN SELECT attname FROM pg_attribute WHERE attrelid=t.oid AND attnum>0 AND NOT attisdropped LOOP
   EXECUTE format('REVOKE ALL (%I) ON %I.%I FROM xcontrol_manager',c,t.nspname,t.relname);
  END LOOP;
 END LOOP;
END $acl$;
GRANT USAGE ON SCHEMA xcontrol TO xcontrol_manager;
GRANT SELECT(id,kind,status,actor,payload_json,cancel_requested,lease_expires_at,config_version,max_attempts,created_at) ON central_tasks TO xcontrol_manager;
GRANT SELECT(id,kind,request_hash,response_json,created_at) ON central_operations TO xcontrol_manager;
GRANT SELECT(operation_id,actor,kind,target_id,created_at) ON central_audit TO xcontrol_manager;
DROP POLICY IF EXISTS central_manager_tasks ON central_tasks;
CREATE POLICY central_manager_tasks ON central_tasks FOR SELECT TO xcontrol_manager
 USING(kind IN ('service_action','backup','verify_backup','release_preflight','deploy_release','rollback_release','sync_postbox','approve_postbox'));
DROP POLICY IF EXISTS central_manager_operations ON central_operations;
CREATE POLICY central_manager_operations ON central_operations FOR SELECT TO xcontrol_manager USING(kind IN ('enqueue_task','set_config'));
DROP POLICY IF EXISTS central_manager_audit ON central_audit;
CREATE POLICY central_manager_audit ON central_audit FOR SELECT TO xcontrol_manager
 USING(kind IN ('enqueue_task','service_action','backup','verify_backup','release_preflight','deploy_release','rollback_release','sync_postbox','approve_postbox','set_config'));
-- Cleanup broker reads policy provenance; it never acknowledges/applies it.
GRANT SELECT ON central_config,central_config_versions,central_switches TO xcontrol_manager;
DROP POLICY IF EXISTS central_manager_config ON central_config;
CREATE POLICY central_manager_config ON central_config FOR SELECT TO xcontrol_manager USING(true);
DROP POLICY IF EXISTS central_manager_versions ON central_config_versions;
CREATE POLICY central_manager_versions ON central_config_versions FOR SELECT TO xcontrol_manager USING(true);
DROP POLICY IF EXISTS central_manager_switches ON central_switches;
CREATE POLICY central_manager_switches ON central_switches FOR SELECT TO xcontrol_manager USING(true);
COMMIT;
