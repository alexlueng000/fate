-- Apply after the consultation migrations. No existing price, balance or order is modified.
INSERT INTO products (code, name, kind, price_cents, currency, quota_amount, bazi_quota,
                      liuyao_quota, active, description, features)
SELECT 'READING_24H_V1', '单问题深度解读', 'consultation', 990, 'CNY', 0, 0,
       0, 1, '一条已有八字或六爻对话，首次回复与五次追问，支付成功起24小时内有效。',
       JSON_OBJECT('consultation', JSON_OBJECT('duration_hours', 24, 'reply_limit', 6))
WHERE NOT EXISTS (SELECT 1 FROM products WHERE code = 'READING_24H_V1');

INSERT INTO app_config (cfg_key, version, is_active, value_json)
SELECT 'reading_first_prompt', 1, 1, JSON_OBJECT('content',
'现在请交付本次单问题首次深度解读。围绕用户刚提出的问题和已明确提供的背景，用三个三级标题组织内容。### 核心观察：复述需要澄清的选择或矛盾，先给出有依据的观察。### 分析依据：明确区分用户事实、命盘或卦象的传统解释及仍然未知的条件；遇到多个选项，分别比较其适用条件、风险和可能改变判断的因素。### 现实建议：列出可执行的核实步骤与复盘条件，最后提出一个有针对性的追问方向。信息不足时给出有条件的分析，不编造经历、来源、概率或事件。不要承诺结果、渲染恐惧、推销或替用户决策。')
WHERE NOT EXISTS (SELECT 1 FROM app_config WHERE cfg_key = 'reading_first_prompt');
