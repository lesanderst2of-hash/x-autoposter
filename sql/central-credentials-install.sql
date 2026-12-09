-- Explicit installation after central-control-install.sql. No role membership or key creation.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
DO $preconditions$ DECLARE unsafe boolean; BEGIN
 IF to_regclass('xcontrol.central_tasks') IS NULL THEN RAISE EXCEPTION 'Install central control first'; END IF;
 IF NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='xcontrol_credential_manager') THEN
  CREATE ROLE xcontrol_credential_manager NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
 END IF;
 IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='xcontrol_credential_manager'
  AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
 OR EXISTS(SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member WHERE r.rolname='xcontrol_credential_manager')
 OR EXISTS(SELECT 1 FROM pg_roles r WHERE r.rolname IN ('anon','authenticated','xcontrol_reader','xcontrol_operator','xcontrol_worker')
  AND pg_has_role(r.oid,'xcontrol_credential_manager','MEMBER')) THEN
  RAISE EXCEPTION 'Credential manager role isolation requires manual review';
 END IF;
 WITH targets AS (SELECT oid FROM pg_roles WHERE rolname='xcontrol_credential_manager')
SELECT EXISTS(SELECT 1 FROM pg_database d JOIN targets t ON d.datdba=t.oid)
 OR EXISTS(SELECT 1 FROM pg_namespace n CROSS JOIN targets t WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' AND (n.nspowner=t.oid OR has_schema_privilege(t.oid,n.oid,'CREATE')))
 OR EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN targets t WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' AND (c.relowner=t.oid
 OR (c.relkind IN ('r','p','v','m','f') AND (has_table_privilege(t.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege(t.oid,c.oid,'INSERT,UPDATE,REFERENCES')))
 OR (c.relkind='S' AND has_sequence_privilege(t.oid,c.oid,'USAGE,UPDATE')))) INTO unsafe;
 IF unsafe THEN
  RAISE EXCEPTION 'Credential manager historical write privileges or ownership require manual review';
 END IF;
END $preconditions$;
SET LOCAL search_path TO xcontrol,pg_catalog;
CREATE TABLE IF NOT EXISTS central_credential_requests (
 task_id TEXT PRIMARY KEY REFERENCES central_tasks(id),
 operation_id TEXT NOT NULL UNIQUE REFERENCES central_operations(id),
 provider TEXT NOT NULL CHECK(provider IN ('tikhub','gemini')),
 action TEXT NOT NULL CHECK(action IN ('rotate','revoke')),
 actor TEXT NOT NULL CHECK(actor ~ '^[A-Za-z0-9@._:+-]{1,128}$'),
 key_id TEXT, envelope_json TEXT, envelope_hash TEXT, created_at TEXT NOT NULL,
 CHECK((action='revoke' AND key_id IS NULL AND envelope_json IS NULL AND envelope_hash IS NULL)
  OR (action='rotate' AND key_id IS NOT NULL AND envelope_hash IS NOT NULL AND key_id ~ '^[A-Za-z0-9_-]{1,64}$' AND envelope_json IS NOT NULL
   AND octet_length(envelope_json)<=16384 AND envelope_hash ~ '^[a-f0-9]{64}$'
   AND envelope_json::jsonb->>'algorithm'='RSA-OAEP-256+A256GCM'
   AND envelope_json::jsonb->>'key_id'=key_id))
);
REVOKE ALL ON central_credential_requests FROM PUBLIC,xcontrol_reader,xcontrol_operator,xcontrol_worker,xcontrol_credential_manager;
DO $columns$ DECLARE c text; r text; BEGIN
 FOR c IN SELECT attname FROM pg_attribute WHERE attrelid='central_credential_requests'::regclass AND attnum>0 AND NOT attisdropped LOOP
  FOREACH r IN ARRAY ARRAY['PUBLIC','xcontrol_reader','xcontrol_operator','xcontrol_worker','xcontrol_credential_manager'] LOOP
   IF r='PUBLIC' THEN EXECUTE format('REVOKE ALL (%I) ON central_credential_requests FROM PUBLIC',c);
   ELSE EXECUTE format('REVOKE ALL (%I) ON central_credential_requests FROM %I',c,r); END IF;
  END LOOP;
  FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
   EXECUTE format('REVOKE ALL (%I) ON central_credential_requests FROM %I',c,r);
  END LOOP;
 END LOOP;
 FOR r IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') LOOP
  EXECUTE format('REVOKE ALL ON central_credential_requests FROM %I',r);
 END LOOP;
END $columns$;
GRANT USAGE ON SCHEMA xcontrol TO xcontrol_credential_manager;
GRANT SELECT(task_id,operation_id,provider,action,actor,key_id,envelope_hash,created_at) ON central_credential_requests TO xcontrol_reader,xcontrol_operator,xcontrol_worker;
GRANT SELECT ON central_credential_requests TO xcontrol_credential_manager;
GRANT SELECT(id,kind,status,actor,payload_json,cancel_requested,lease_expires_at) ON central_tasks TO xcontrol_credential_manager;
GRANT SELECT(id,kind,response_json) ON central_operations TO xcontrol_credential_manager;
GRANT INSERT ON central_credential_requests TO xcontrol_operator;
ALTER TABLE central_credential_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE central_credential_requests FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_credentials_read ON central_credential_requests;
CREATE POLICY central_credentials_read ON central_credential_requests FOR SELECT TO xcontrol_reader,xcontrol_operator,xcontrol_worker,xcontrol_credential_manager USING(true);
DROP POLICY IF EXISTS central_credentials_insert ON central_credential_requests;
CREATE POLICY central_credentials_insert ON central_credential_requests FOR INSERT TO xcontrol_operator WITH CHECK (
 EXISTS(SELECT 1 FROM central_tasks t WHERE t.id=task_id AND t.kind='credential_change'
  AND t.status='queued' AND t.actor=central_credential_requests.actor AND t.max_attempts=1
  AND t.config_version IS NULL AND t.payload_json::jsonb=jsonb_build_object('request_id',operation_id))
 AND EXISTS(SELECT 1 FROM central_operations o WHERE o.id=operation_id AND o.kind='enqueue_task'
  AND o.response_json::jsonb->>'task_id'=task_id AND o.response_json::jsonb->>'operation_id'=operation_id
  AND o.response_json::jsonb->>'accepted'='true')
);
-- Immutable: no UPDATE or DELETE grant/policy for any application role.
DROP POLICY IF EXISTS central_credentials_manager_tasks ON central_tasks;
CREATE POLICY central_credentials_manager_tasks ON central_tasks FOR SELECT TO xcontrol_credential_manager USING(kind='credential_change');
DROP POLICY IF EXISTS central_credentials_manager_operations ON central_operations;
CREATE POLICY central_credentials_manager_operations ON central_operations FOR SELECT TO xcontrol_credential_manager USING(kind='enqueue_task');
COMMIT;
