-- Roll back capability without deleting history or rebuilding the publisher table.
-- First disable CONTENT_MANUAL_PUBLICATION_ENABLED and CONTENT_CHAT_MANUAL_ONLY,
-- stop the existing timer, await inactive worker, and preserve pending/uncertain receipts.
BEGIN;
REVOKE ALL ON xstudio.studio_publications FROM xstudio_publication_requester;
REVOKE SELECT ON xstudio.studio_drafts FROM xstudio_publication_requester;
-- Retain table, roles, nullable historical scores and owner_manual records.
-- Do not restore NOT NULL while historical manual rows exist.
COMMIT;
