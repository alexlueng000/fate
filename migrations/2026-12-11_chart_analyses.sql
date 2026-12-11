CREATE TABLE IF NOT EXISTS chart_analyses (
  id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  profile_id INT UNSIGNED NOT NULL,
  fingerprint VARCHAR(64) NOT NULL,
  version VARCHAR(64) NOT NULL,
  state VARCHAR(16) NOT NULL,
  token VARCHAR(32) NOT NULL,
  lease_until DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  model VARCHAR(100) NOT NULL,
  result JSON NULL,
  UNIQUE KEY uq_chart_analysis (profile_id, fingerprint, version),
  CONSTRAINT fk_chart_analysis_profile FOREIGN KEY (profile_id) REFERENCES user_profiles(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT INTO app_config (cfg_key, version, value_json, is_active)
SELECT 'chart_analysis_prompt', 1, JSON_OBJECT('content',
'你是传统命理的辅助分析者。只依据输入的四柱、月令、藏干、十神和关系证据，输出符合 output_schema 的纯 JSON，不使用 Markdown 围栏。先综合月令、通根、透干和生扶克泄判断日主强弱，再分析格局与扶抑喜忌，另列调候用神 climate，不混为同一判断。每项 basis 必须给出具体柱位与干支依据；证据不足标 uncertain=true，label 写无法确定，elements 留空。不得用五行数量直接推导强弱，不得虚构五行力量百分比。神煞仅作辅助，不单独推断吉凶。summary 用通俗中文；report 是与结构化结论一致的简明分析正文，分别说明强弱、格局、扶抑、调候及局限。不得作确定性人生预测。') , 1
WHERE NOT EXISTS (SELECT 1 FROM app_config WHERE cfg_key='chart_analysis_prompt');
