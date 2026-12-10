-- Migration: New-user "Request account" workflow — registration_requests columns + waiver URL seed
-- EP-0069 / ADR-0007  2026-12-04  (BL-0061, BL-0062, BL-0063; DEC-0029, DEC-0030)
--
-- Run BEFORE the matching ketch-api code reaches the environment. The ORM selects every
-- mapped column, so code without these columns in the database fails on every
-- registration read and write (500s on the Register page and the Members page).
--
--   Staging:    run this file, then merge the ketch-api PR into `staging`.
--   Production: run this file, then merge staging -> main for R-0013.
--
-- Not re-runnable as a whole: MySQL 8 has no ADD COLUMN IF NOT EXISTS. The run sheet
-- (kctc-docs testing/EP-0069_Champion_Run_Sheet.md) checks first whether the columns
-- already exist and which key column `settings` has; if that check fails it runs step 1
-- only. Step 2 on its own is safe to re-run.
--
-- Rollback: migrations/2026-12-04_registration_requests_new_user_workflow_rollback.sql
-- (only after the code is rolled back too).

-- ── 1. New columns on registration_requests ─────────────────────────────────
-- household_address: one free-text line, max 255 characters (= households.address).
--   utf8mb4 is explicit so the API's 255-character limit (Python code points) is the
--   column's limit for any input, including 4-byte characters (SR-20).
-- under_18: 1 / 0 as submitted; NULL for older rows and once cleared (FR-24).
-- review_note: set only when the system, not an admin, rejects a request (FR-22).
-- All three are NULLable, so existing rows need no backfill (FR-13).

ALTER TABLE registration_requests
    ADD COLUMN household_address VARCHAR(255) CHARACTER SET utf8mb4 NULL AFTER phone,
    ADD COLUMN under_18          TINYINT(1) NULL AFTER household_address,
    ADD COLUMN review_note       VARCHAR(100) NULL AFTER reviewed_at;

-- ── 2. Seed the Waiver Sign-up Page URL with the FR-1 initial value ──────────
-- Keeps an existing value if an admin has already saved one. The API falls back to the
-- same value (app/core/waiver_url.py WAIVER_SIGNUP_URL_DEFAULT) if the row is missing,
-- so this step is not blocking.
--
-- CHECK FIRST (`SHOW COLUMNS FROM settings;`): the ORM maps the primary key as `key`
-- (app/models/models.py, class Setting) and every get_setting/set_setting call uses it,
-- but migrations/2026-05-22 and 2026-05-23 inserted into `settings (key_name, value,
-- description)`. If the table shows `key_name` instead of `key`, do not run this step;
-- report the SHOW COLUMNS output (TD-0027).

INSERT INTO settings (`key`, `value`)
VALUES ('waiver_signup_url', 'https://ken-carylranch.org/trail-club-signup-and-volunteer-waiver/')
ON DUPLICATE KEY UPDATE `key` = `key`;

-- ── 3. Verify ───────────────────────────────────────────────────────────────

SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, CHARACTER_SET_NAME
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = DATABASE()
  AND TABLE_NAME = 'registration_requests'
  AND COLUMN_NAME IN ('household_address', 'under_18', 'review_note')
ORDER BY ORDINAL_POSITION;

SELECT `key`, `value` FROM settings WHERE `key` = 'waiver_signup_url';
