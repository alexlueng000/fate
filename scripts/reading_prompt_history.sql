-- Only needed on installations without the existing admin revision table.
CREATE TABLE IF NOT EXISTS app_config_revisions (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  cfg_key VARCHAR(128) NOT NULL,
  version INT NOT NULL,
  value_json JSON NOT NULL,
  editor_id BIGINT UNSIGNED NULL,
  comment VARCHAR(255) NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_config_revision (cfg_key, version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
