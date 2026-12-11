"""Profile-locked reservation; no database locks held during model calls."""
import hashlib
import json
import uuid
from datetime import datetime, timedelta
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, text
from app.models.profile import UserProfile
from app.models.chart_analysis import ChartAnalysis
from app.bazi_engine.interpretation import facts_for, Interpretation, VERSION
from app.config import settings


def configuration(db):
    row = db.execute(text("SELECT value_json FROM app_config WHERE cfg_key='chart_analysis_prompt' AND is_active=1 ORDER BY version DESC LIMIT 1")).first()
    if not row:
        raise HTTPException(503, '命盘分析配置尚未初始化，请联系管理员执行数据库迁移。')
    value = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    prompt = value.get('content', '')
    if not prompt.strip():
        raise HTTPException(503, '命盘分析提示词未配置')
    version = VERSION + '-' + hashlib.sha256((prompt + settings.deepseek_model).encode()).hexdigest()[:20]
    return prompt, version


def prepare(db, user_id, generate=False):
    prompt, version = configuration(db)
    profile = db.scalar(select(UserProfile).where(UserProfile.user_id == user_id).with_for_update())
    if not profile:
        raise HTTPException(400, '请先完善个人档案')
    try:
        fingerprint, facts = facts_for(profile.bazi_chart)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(422, '四柱信息不完整，请先核对档案') from exc
    job = db.scalar(select(ChartAnalysis).where(ChartAnalysis.profile_id == profile.id, ChartAnalysis.fingerprint == fingerprint, ChartAnalysis.version == version))
    now = datetime.utcnow()
    if job and job.state == 'pending' and job.lease_until <= now:
        job.state = 'failed'
    reservation = None
    if generate and (not job or job.state == 'failed'):
        if job and (now - job.updated_at).total_seconds() < 30:
            raise HTTPException(429, '请稍候再重试')
        if not job:
            job = ChartAnalysis(profile_id=profile.id, fingerprint=fingerprint, version=version)
            db.add(job)
        job.state, job.token = 'pending', uuid.uuid4().hex
        job.lease_until = now + timedelta(minutes=30)
        job.updated_at, job.model, job.result = now, settings.deepseek_model, None
        db.flush()
        reservation = {'id': job.id, 'token': job.token, 'facts': facts, 'prompt': prompt, 'model': job.model}
    payload = {'state': job.state if job else 'idle', 'fingerprint': fingerprint, 'version': version, 'facts': facts,
               'result': job.result if job and job.state == 'succeeded' else None}
    db.commit()
    return payload, reservation


def run_analysis(reservation):
    from app.db import SessionLocal
    from app.chat.deepseek_client import call_deepseek, set_caller
    result = None
    try:
        set_caller('chart_analysis')
        messages = [
            {'role': 'system', 'content': reservation['prompt']},
            {'role': 'user', 'content': json.dumps({'facts': reservation['facts'], 'output_schema': Interpretation.model_json_schema()}, ensure_ascii=False)},
        ]
        # A single correction call is allowed; provider failures are not retried here.
        for attempt in range(2):
            raw = call_deepseek(messages, model=reservation['model'], thinking=False, require_complete=True)
            try:
                result = Interpretation.model_validate_json(raw).model_dump(mode='json')
                break
            except ValidationError as exc:
                from app.core.logging import get_logger
                errors = exc.errors(include_input=False, include_context=False, include_url=False)
                label = None
                try:
                    parsed = json.loads(raw)
                    strength = parsed.get('strength') if isinstance(parsed, dict) else None
                    if isinstance(strength, dict) and isinstance(strength.get('label'), str):
                        label = strength['label'][:100]
                except (ValueError, TypeError):
                    pass
                get_logger('chart_analysis').error(
                    'analysis_validation_failed', job_id=reservation['id'],
                    model=reservation['model'], attempt=attempt + 1,
                    strength_label=label, errors=errors,
                )
                if attempt == 1:
                    break
                messages.extend([
                    {'role': 'assistant', 'content': raw},
                    {'role': 'user', 'content': '上次结果未通过校验。请根据原始事实与 output_schema 纠正，返回完整 JSON，不要 Markdown 代码块；不要为了通过校验编造结论。校验错误：' + json.dumps(errors, ensure_ascii=False)},
                ])
    except ValidationError as exc:
        from app.core.logging import get_logger
        # Exclude model output and validation context from diagnostic logs.
        get_logger('chart_analysis').error(
            'analysis_validation_failed',
            job_id=reservation['id'],
            model=reservation['model'],
            errors=exc.errors(include_input=False, include_context=False, include_url=False),
        )
    except Exception as exc:
        from app.core.logging import get_logger
        get_logger('chart_analysis').error(
            'analysis_generation_failed',
            job_id=reservation['id'],
            model=reservation['model'],
            error_type=type(exc).__name__,
            error=str(exc),
        )
    with SessionLocal() as db:
        job = db.scalar(select(ChartAnalysis).where(ChartAnalysis.id == reservation['id']).with_for_update())
        if job and job.state == 'pending' and job.token == reservation['token'] and job.lease_until > datetime.utcnow():
            job.result, job.state = result, 'succeeded' if result else 'failed'
            job.updated_at = datetime.utcnow()
            db.commit()


def cached_analysis(db, profile_id, chart):
    """Reuse only a matching, current-version interpretation in new reports."""
    _, version = configuration(db)
    fingerprint, _ = facts_for(chart)
    job = db.scalar(select(ChartAnalysis).where(ChartAnalysis.profile_id == profile_id,
        ChartAnalysis.fingerprint == fingerprint, ChartAnalysis.version == version, ChartAnalysis.state == 'succeeded'))
    return job.result if job else None
