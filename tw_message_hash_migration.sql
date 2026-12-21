-- Add persistent content hashes and reconciliation timestamps to TW messages.
-- Safe to re-run on MariaDB versions supporting ADD COLUMN IF NOT EXISTS.

ALTER TABLE tw_messages
    ADD COLUMN IF NOT EXISTS msg_content_hash CHAR(64) DEFAULT NULL,
    ADD COLUMN IF NOT EXISTS msg_last_checked_at DATETIME DEFAULT NULL;
