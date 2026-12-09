-- Allow the explicit per-post publish_now task.
-- Does not change roles, secrets, planner insert rights, or existing rows.
-- Apply once in the production xcontrol schema before operators enqueue it.
-- Re-running replaces the same check; it does not grant system:planner this kind.
BEGIN;
SELECT pg_advisory_xact_lock(739102461);
SET LOCAL search_path TO xcontrol,pg_catalog;
DO $prerequisites$ BEGIN
 IF to_regclass('xcontrol.central_tasks') IS NULL THEN
  RAISE EXCEPTION 'Install central control before publish_now';
 END IF;
END $prerequisites$;
ALTER TABLE central_tasks DROP CONSTRAINT IF EXISTS central_tasks_kind_check;
ALTER TABLE central_tasks ADD CONSTRAINT central_tasks_kind_check CHECK (kind IN (
 'diagnostic_snapshot','collect_tikhub','build_topics','generate_text','audit_text','generate_image',
 'approve_draft','publish_inventory','reconcile','apply_config','connection_test','service_action',
 'backup','verify_backup','edit_draft','freeze_draft','cancel_local','host_media','review_image',
 'edit_topic','merge_topics','split_topic','block_source','set_runtime_pause','edit_remote',
 'cancel_remote','credential_change','release_preflight','deploy_release','rollback_release',
 'sync_postbox','approve_postbox','reject_postbox','publish_now'));
COMMIT;
