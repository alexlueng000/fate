-- Run once before deploying the new API. Existing mailboxes require proof.
ALTER TABLE users
  ADD COLUMN email_verified_at DATETIME NULL,
  ADD COLUMN google_sub VARCHAR(255) CHARACTER SET ascii COLLATE ascii_bin NULL,
  ADD UNIQUE KEY uq_users_google_sub (google_sub);
