-- Non-destructive rollback. First stop ONLY the future analytics service and
-- restore the previous console Worker. Leave original publisher/timers alone.
-- Existing evidence, reservations, reports and approval history are retained.
BEGIN;
SELECT pg_advisory_xact_lock(739102453);
REVOKE ALL ON SCHEMA xanalytics FROM xanalytics_read,xanalytics_write;
-- Application membership was deliberately NOT granted by the installation.
-- Revoke any reviewed deployment-specific membership separately if installed.
-- Do not DROP the schema/tables or erase unknown-charge records.
COMMIT;
