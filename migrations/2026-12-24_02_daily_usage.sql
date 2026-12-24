-- MySQL 8. Apply after code deployment. The last transaction starts shadow accounting. Enable accounts in admin.
CREATE TABLE IF NOT EXISTS daily_usage (
  user_id BIGINT UNSIGNED NOT NULL,
  request_key VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  business_date DATE NOT NULL,
  bucket VARCHAR(32) NOT NULL,
  source VARCHAR(16) NOT NULL,
  state VARCHAR(16) NOT NULL,
  token VARCHAR(32) NOT NULL,
  lease_until DATETIME NOT NULL,
  policy_version INT NOT NULL,
  PRIMARY KEY(user_id,request_key),
  INDEX ix_usage_day(user_id,business_date,bucket,state),
  INDEX ix_usage_hold(user_id,state,lease_until)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

START TRANSACTION;
INSERT INTO app_config (cfg_key,version,is_active,value_json,comment)
SELECT 'daily_quota',1,1,JSON_OBJECT('bazi_chat',10,'liuyao_opening',1,'liuyao_followup',3,'user_ids',JSON_ARRAY()),'北京时间每日免费次数'
WHERE NOT EXISTS (SELECT 1 FROM app_config WHERE cfg_key='daily_quota');
INSERT INTO app_config_revisions(cfg_key,version,value_json,comment)
SELECT cfg_key,version,value_json,comment FROM app_config c WHERE cfg_key='daily_quota'
  AND NOT EXISTS (SELECT 1 FROM app_config_revisions r WHERE r.cfg_key=c.cfg_key AND r.version=c.version);
COMMIT;
-- To roll back, drain active turns first. Keep daily_usage for replay and audit.
-- UPDATE app_config SET is_active=0 WHERE cfg_key='daily_quota';
