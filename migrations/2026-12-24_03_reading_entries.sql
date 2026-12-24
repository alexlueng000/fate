-- MySQL 8. Apply before rolling out the API. No backfill of inferred questions.
CREATE TABLE IF NOT EXISTS reading_entries (
  id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
  user_id BIGINT UNSIGNED NOT NULL, conversation_id BIGINT UNSIGNED NOT NULL,
  code VARCHAR(64) NOT NULL, price_cents INT NOT NULL, question TEXT NOT NULL,
  background TEXT NOT NULL, focus TEXT NOT NULL, partner_id BIGINT UNSIGNED NULL,
  order_id BIGINT UNSIGNED NULL UNIQUE, expires_at DATETIME NOT NULL,
  INDEX ix_entry_owner(user_id,conversation_id), INDEX ix_entry_expiry(expires_at),
  INDEX ix_entry_conversation(conversation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

SET @ddl = IF(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema=DATABASE()
 AND table_name='consultation_requests' AND column_name='user_message_id'), 'SELECT 1',
 'ALTER TABLE consultation_requests ADD COLUMN user_message_id BIGINT UNSIGNED NULL');
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
SET @ddl = IF(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema=DATABASE()
 AND table_name='reading_reports' AND column_name='attempts'), 'SELECT 1',
 'ALTER TABLE reading_reports ADD COLUMN attempts INT NOT NULL DEFAULT 0');
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
