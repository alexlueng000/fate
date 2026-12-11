# Chart analysis rollout

## Deployment

1. Run `migrations/2026-12-11_chart_analyses.sql` against the application's MySQL database before enabling the new API.
2. Deploy backend and frontend. Reuse the existing DeepSeek configuration; no new secret is required.
3. Open `/profile/view`, select “生成命盘分析”, and wait for the saved result. Refreshing reads the cache and never initiates generation.

The SQL creates a new table and seeds the active `chart_analysis_prompt` in `app_config` without replacing existing configuration. Existing profile JSON and historical reports are retained. A missing migration/config returns a clear 503 instead of running an untracked model call.

## Contract and lifecycle

- Authenticated GET/POST `/api/profile/analysis` always resolve the current user's stored profile; callers cannot supply another profile ID or arbitrary prompt.
- GET returns facts and state (`idle`, `pending`, `failed`, `succeeded`). POST reserves a background job; completed results are reused.
- A row lock on the owned profile serializes reservations. The unique key is profile ID, stable chart fingerprint, and analysis/prompt/model version. Locks are released before calling the model.
- Worker completion uses an attempt token and 30-minute lease. Abandoned work can be retried after expiry; late workers cannot overwrite a newer attempt. Failures have a 30-second retry cooldown. Deployments or worker crashes may require an explicit retry after lease expiry.
- Changed pillars, calculation metadata or birth timestamp produce a new fingerprint. Old rows remain for audit but are not returned as current results. Deleting the profile cascades to its analyses.
- AI JSON is validated before storage. Unknown fields, conflicting favorable/unfavorable elements, missing evidence, invalid element names and uncertain findings with definitive labels are rejected.
- No five-element strength percentages are generated. `climate` is separate from `useful` (support/suppression).
- The saved analysis contains its own prose report, so the card and that report use identical results. Newly generated full reports receive a matching cached analysis as context. Historical reports are not rewritten; semantic consistency of newly generated prose still needs human review.

## Deterministic shensha scope

Version 1 covers Tianyi and Lu by **day stem**, and Yima/Taohua by **year and day branch**, checking all four target branches. Evidence identifies both source and target. Repeated marks from different source rules retain both explanations; the UI counts distinct names.

These are explicitly scoped traditional lookup conventions, not an exhaustive or unanimous school of shensha. No matches means no match under these four rules, not “no shensha”. Tianyi uses the common combined lookup without a day/night split. Reference: [San Ming Tong Hui, volume 3](https://zh.wikisource.org/zh/三命通會/卷三). Lu uses the day-stem Lin-Guan branch; Yima/Taohua use the conventional branch trine groups. No individual marker determines good/bad fortune.

## Verification and limits

Unit/integration tests use SQLite, not production MySQL, to verify cache states, fingerprint/version changes, validation, ownership and attempt fencing. Browser tests mock model responses and check generation, reload caching and synchronized labels on desktop/mobile. No production migration or live paid model call is performed by these tests.

Before production rollout, validate the SQL on a staging copy and review generated interpretations with a qualified domain reviewer. Model JSON validity does not establish traditional interpretive accuracy. The UI labels conclusions as AI-assisted and allows “无法确定”.
