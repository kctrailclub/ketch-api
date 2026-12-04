-- Rollback for 2026-12-04_registration_requests_new_user_workflow.sql (EP-0069 / ADR-0007)
--
-- Run ONLY after the EP-0069 ketch-api code has been rolled back on the same environment:
-- the EP-0069 code reads these columns and fails without them.
--
-- Dropping household_address and under_18 permanently removes any addresses and Under 18
-- answers still held on requests. Rows the retention job deleted or rejected stay
-- deleted / rejected; this does not undo retention.

ALTER TABLE registration_requests
    DROP COLUMN review_note,
    DROP COLUMN under_18,
    DROP COLUMN household_address;

-- The waiver_signup_url setting is harmless to older code (nothing reads it). Leave it, or:
-- DELETE FROM settings WHERE `key` = 'waiver_signup_url';
