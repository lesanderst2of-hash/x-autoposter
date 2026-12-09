-- First disable CONTENT_WORKBENCH_ENABLED on the existing worker and console.
-- Stop no publisher timers and retain all draft revisions, receipts and costs.
BEGIN;
SELECT pg_advisory_xact_lock(739102458);
REVOKE ALL ON SCHEMA xstudio FROM xstudio_reader,xstudio_editor,xstudio_reviewer;
-- Revoke reviewed deployment-specific role memberships separately, if installed.
-- No DROP, DELETE, queue rewrite, source reset or ledger cleanup.
COMMIT;
