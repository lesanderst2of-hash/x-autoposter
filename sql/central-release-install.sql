-- Explicit reviewed installation after central-control-install.sql and core.
-- No LOGIN, password, membership, deployment, publication ownership handoff or
-- publisher privilege is provisioned here. A separately reviewed NOINHERIT
-- LOGIN may be granted only xcontrol_release_observer afterwards.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
SET LOCAL search_path TO pg_catalog;
DO $prerequisites$ DECLARE relation_name TEXT; BEGIN
 FOREACH relation_name IN ARRAY ARRAY['xcontrol.central_control','xcontrol.central_switches',
   'xcontrol.central_config','xautoposter.posts','xautoposter.control'] LOOP
  IF to_regclass(relation_name) IS NULL THEN
   RAISE EXCEPTION 'Install central control and core before release observation';
  END IF;
 END LOOP;
 IF EXISTS(SELECT FROM pg_class WHERE oid IN ('xcontrol.central_control'::regclass,
   'xcontrol.central_switches'::regclass,'xcontrol.central_config'::regclass)
   AND (NOT relrowsecurity OR NOT relforcerowsecurity)) THEN
  RAISE EXCEPTION 'Central control RLS requires independent review';
 END IF;
END $prerequisites$;
DO $role$ DECLARE observer_oid OID; BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='xcontrol_release_observer') THEN
  CREATE ROLE xcontrol_release_observer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
   NOCREATEROLE NOREPLICATION NOBYPASSRLS;
 END IF;
 SELECT oid INTO observer_oid FROM pg_roles WHERE rolname='xcontrol_release_observer';
 IF EXISTS(SELECT FROM pg_roles WHERE oid=observer_oid AND
   (rolcanlogin OR rolinherit OR rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication))
  OR EXISTS(SELECT FROM pg_auth_members WHERE member=observer_oid)
  OR EXISTS(SELECT FROM pg_shdepend WHERE refclassid='pg_authid'::regclass
     AND refobjid=observer_oid AND deptype='o')
  OR EXISTS(SELECT FROM pg_roles WHERE rolname IN ('anon','authenticated','xcontrol_reader',
     'xcontrol_operator','xcontrol_worker','xcontrol_manager','xstudio_reader','xstudio_editor','xstudio_reviewer')
     AND pg_has_role(oid,observer_oid,'MEMBER')) THEN
  RAISE EXCEPTION 'Existing release observer role requires independent privilege review';
 END IF;
END $role$;

CREATE TABLE IF NOT EXISTS xcontrol.central_release_lineage (
 id INTEGER PRIMARY KEY CHECK(id=1),
 history_id TEXT NOT NULL CHECK(history_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'),
 ownership_epoch BIGINT NOT NULL CHECK(ownership_epoch>=1),
 publication_owner TEXT NOT NULL CHECK(publication_owner IN ('central','legacy','unknown'))
);
-- The installation owner alone may perform a separately reviewed lineage
-- handoff. Reinstallation preserves every existing history/epoch/owner value.
ALTER TABLE xcontrol.central_release_lineage NO FORCE ROW LEVEL SECURITY;
INSERT INTO xcontrol.central_release_lineage(id,history_id,ownership_epoch,publication_owner)
 VALUES(1,pg_catalog.gen_random_uuid()::text,1,'unknown') ON CONFLICT(id) DO NOTHING;

DO $acl$ DECLARE item RECORD; schema_name TEXT; grantee_name TEXT; observer_oid OID; BEGIN
 SELECT oid INTO observer_oid FROM pg_roles WHERE rolname='xcontrol_release_observer';
 -- Clear only this new observer's historical direct grants, including column
 -- ACLs. NULL ACLs and PUBLIC defaults are not direct grants to this role.
 -- Do not REVOKE unrelated managed-extension objects the installer cannot own.
 FOR schema_name IN SELECT nspname FROM pg_namespace
  WHERE nspname!~'^pg_' AND nspname<>'information_schema'
   AND EXISTS(SELECT FROM aclexplode(nspacl) acl WHERE acl.grantee=observer_oid) LOOP
  EXECUTE format('REVOKE ALL ON SCHEMA %I FROM xcontrol_release_observer',schema_name);
 END LOOP;
 FOR item IN SELECT c.oid,n.nspname,c.relname,c.relkind FROM pg_class c
  JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema'
    AND c.relkind IN ('r','p','v','m','f','S')
    AND EXISTS(SELECT FROM aclexplode(c.relacl) acl WHERE acl.grantee=observer_oid) LOOP
  IF item.relkind='S' THEN
   EXECUTE format('REVOKE ALL ON SEQUENCE %I.%I FROM xcontrol_release_observer',item.nspname,item.relname);
  ELSE
   EXECUTE format('REVOKE ALL ON %I.%I FROM xcontrol_release_observer',item.nspname,item.relname);
  END IF;
 END LOOP;
 -- A column grant can exist without any table-level grant to the observer.
 FOR item IN SELECT n.nspname,c.relname,a.attname FROM pg_attribute a
  JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema'
   AND c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT a.attisdropped
   AND EXISTS(SELECT FROM aclexplode(a.attacl) acl WHERE acl.grantee=observer_oid) LOOP
  EXECUTE format('REVOKE ALL (%I) ON %I.%I FROM xcontrol_release_observer',item.attname,item.nspname,item.relname);
 END LOOP;
 FOR item IN SELECT p.oid::regprocedure AS signature FROM pg_proc p
  JOIN pg_namespace n ON n.oid=p.pronamespace
  WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema'
   AND EXISTS(SELECT FROM aclexplode(p.proacl) acl WHERE acl.grantee=observer_oid) LOOP
  EXECUTE format('REVOKE ALL ON ROUTINE %s FROM xcontrol_release_observer',item.signature);
 END LOOP;
 -- A non-owner REVOKE can emit only a warning and leave another grantor's ACL.
 -- Never convert that case into successful cleanup of a real historical grant.
 IF EXISTS(
  SELECT FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) acl
   WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema' AND acl.grantee=observer_oid
  UNION ALL
  SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   CROSS JOIN LATERAL aclexplode(c.relacl) acl
   WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema'
    AND c.relkind IN ('r','p','v','m','f','S') AND acl.grantee=observer_oid
  UNION ALL
  SELECT FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
   JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl
   WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema'
    AND c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT a.attisdropped AND acl.grantee=observer_oid
  UNION ALL
  SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
   CROSS JOIN LATERAL aclexplode(p.proacl) acl
   WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema' AND acl.grantee=observer_oid
 ) THEN
  RAISE EXCEPTION 'Residual direct release observer grants require independent privilege review';
 END IF;
 -- No application role, PUBLIC default ACL or historical grantee may write or
 -- read the new lineage table. Ownership is not transferred by this installer.
 IF EXISTS(SELECT FROM pg_class c JOIN pg_roles r ON r.oid=c.relowner
  WHERE c.oid='xcontrol.central_release_lineage'::regclass AND r.rolname IN
   ('xcontrol_release_observer','xcontrol_reader','xcontrol_operator','xcontrol_worker','xcontrol_manager',
    'anon','authenticated','xstudio_reader','xstudio_editor','xstudio_reviewer')) THEN
  RAISE EXCEPTION 'Existing release lineage ownership requires independent review';
 END IF;
 FOR grantee_name IN SELECT rolname FROM pg_roles
  WHERE oid<>(SELECT relowner FROM pg_class WHERE oid='xcontrol.central_release_lineage'::regclass) LOOP
  EXECUTE format('REVOKE ALL ON xcontrol.central_release_lineage FROM %I',grantee_name);
  EXECUTE format('REVOKE ALL (id,history_id,ownership_epoch,publication_owner) ON xcontrol.central_release_lineage FROM %I',grantee_name);
 END LOOP;
 REVOKE ALL ON xcontrol.central_release_lineage FROM PUBLIC;
 REVOKE ALL (id,history_id,ownership_epoch,publication_owner) ON xcontrol.central_release_lineage FROM PUBLIC;
END $acl$;
GRANT USAGE ON SCHEMA xcontrol,xautoposter TO xcontrol_release_observer;
GRANT SELECT(id,revision,desired_paused,event_seq) ON xcontrol.central_control TO xcontrol_release_observer;
GRANT SELECT(module,revision,desired_paused) ON xcontrol.central_switches TO xcontrol_release_observer;
-- config.id is deliberately not granted: read the singleton without WHERE id.
GRANT SELECT(desired_version,applied_version,applied_json) ON xcontrol.central_config TO xcontrol_release_observer;
GRANT SELECT(id,history_id,ownership_epoch,publication_owner) ON xcontrol.central_release_lineage TO xcontrol_release_observer;
GRANT SELECT(status) ON xautoposter.posts TO xcontrol_release_observer;
GRANT SELECT(id,paused) ON xautoposter.control TO xcontrol_release_observer;

DROP POLICY IF EXISTS central_release_observer_read ON xcontrol.central_control;
CREATE POLICY central_release_observer_read ON xcontrol.central_control FOR SELECT
 TO xcontrol_release_observer USING(id=1);
DROP POLICY IF EXISTS central_release_observer_read ON xcontrol.central_switches;
CREATE POLICY central_release_observer_read ON xcontrol.central_switches FOR SELECT
 TO xcontrol_release_observer USING(module='global');
DROP POLICY IF EXISTS central_release_observer_read ON xcontrol.central_config;
CREATE POLICY central_release_observer_read ON xcontrol.central_config FOR SELECT
 TO xcontrol_release_observer USING(id=1);
ALTER TABLE xcontrol.central_release_lineage ENABLE ROW LEVEL SECURITY;
ALTER TABLE xcontrol.central_release_lineage FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS central_release_observer_read ON xcontrol.central_release_lineage;
CREATE POLICY central_release_observer_read ON xcontrol.central_release_lineage FOR SELECT
 TO xcontrol_release_observer USING(id=1);
-- Preserve core RLS enable/force switches and all legacy policies. Enabling RLS
-- on an older core here would silently revoke its publisher's existing DML.
-- These policies also work on installations whose reviewed core already uses
-- RLS. Column ACLs remain effective whether core RLS is enabled or disabled.
DROP POLICY IF EXISTS central_release_observer_read ON xautoposter.posts;
CREATE POLICY central_release_observer_read ON xautoposter.posts FOR SELECT
 TO xcontrol_release_observer USING(true);
DROP POLICY IF EXISTS central_release_observer_read ON xautoposter.control;
CREATE POLICY central_release_observer_read ON xautoposter.control FOR SELECT
 TO xcontrol_release_observer USING(id=1);

DO $effective_acl$ BEGIN
 -- PUBLIC grants cannot be subtracted for one role. Refuse unsafe defaults
 -- rather than broadening/revoking another application's permissions here.
 IF EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema' AND c.relkind IN ('r','p','v','m','f')
  AND (has_table_privilege('xcontrol_release_observer',c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
       OR has_any_column_privilege('xcontrol_release_observer',c.oid,'INSERT,UPDATE,REFERENCES'))) THEN
  RAISE EXCEPTION 'Effective release observer writes require independent privilege review';
 END IF;
 IF EXISTS(SELECT FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
  JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema'
   AND c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT a.attisdropped
   AND has_column_privilege('xcontrol_release_observer',c.oid,a.attnum,'SELECT')
   AND NOT (n.nspname='xcontrol' AND
    (c.relname='central_control' AND a.attname IN ('id','revision','desired_paused','event_seq')
     OR c.relname='central_switches' AND a.attname IN ('module','revision','desired_paused')
     OR c.relname='central_config' AND a.attname IN ('desired_version','applied_version','applied_json')
     OR c.relname='central_release_lineage' AND a.attname IN ('id','history_id','ownership_epoch','publication_owner'))
    OR n.nspname='xautoposter' AND
     (c.relname='posts' AND a.attname='status' OR c.relname='control' AND a.attname IN ('id','paused'))
    -- These two extension-provided statistics views have PUBLIC SELECT by
    -- PostgreSQL design. Name/schema alone never establishes extension identity.
    OR c.relkind='v' AND c.relname IN ('pg_stat_statements','pg_stat_statements_info')
     AND EXISTS(SELECT FROM pg_catalog.pg_depend d JOIN pg_catalog.pg_extension e ON e.oid=d.refobjid
      WHERE d.classid='pg_catalog.pg_class'::regclass AND d.objid=c.oid AND d.objsubid=0
       AND d.refclassid='pg_catalog.pg_extension'::regclass AND d.refobjsubid=0 AND d.deptype='e'
       AND e.extname='pg_stat_statements' AND e.extnamespace=n.oid))) THEN
  RAISE EXCEPTION 'Effective release observer reads require independent privilege review';
 END IF;
 IF EXISTS(SELECT FROM pg_policy p WHERE p.polrelid IN
   ('xcontrol.central_control'::regclass,'xcontrol.central_switches'::regclass,
    'xcontrol.central_config'::regclass,'xcontrol.central_release_lineage'::regclass,
    'xautoposter.posts'::regclass,'xautoposter.control'::regclass)
   AND p.polcmd IN ('r','*') AND NOT p.polpermissive
   AND (0=ANY(p.polroles) OR (SELECT oid FROM pg_roles WHERE rolname='xcontrol_release_observer')=ANY(p.polroles))) THEN
  RAISE EXCEPTION 'Release observer restrictive policies require independent review';
 END IF;
END $effective_acl$;
COMMIT;
