"""Isolated transaction tests. No production DB, payment or AI calls."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text, delete

from app.test.test_completed_reply import sessions, ANSWER, CHART
from app.test.test_bazi_opening_request import openings, finish
from app.models.chat import Conversation, Message
from app.models.consultation import ConsultationRequest
from app.models.daily_usage import DailyUsage
from app.models.liuyao_opening_request import LiuyaoOpeningRequest
from app.models.quota import UserQuota
from app.models.profile import UserProfile
from app.schemas.chat import ChatStartReq
from app.services import daily_quota as quota
from app.services.bazi_opening_request import reserve_opening
from app.services.personal_report_request import reserve_report
from app.services.liuyao_opening_request import reserve_opening as open_hexagram
from app.services.chat_turn_request import reserve_turn, mark_failed
from app.services.completed_reply import save_completed_exchange

LIMITS = dict(bazi_chat=1, liuyao_opening=1, liuyao_followup=3)


@pytest.fixture
def daily(openings):
    with openings() as db:
        for model in (DailyUsage, ConsultationRequest, LiuyaoOpeningRequest):
            model.__table__.create(db.get_bind())
        db.execute(text("CREATE TABLE users(id INTEGER PRIMARY KEY)"))
        db.execute(text("INSERT INTO users VALUES (1)"))
        db.execute(text("CREATE TABLE app_config(cfg_key TEXT, value_json TEXT, version INT, is_active INT)"))
        db.execute(text("INSERT INTO app_config VALUES ('daily_quota',:data,5,1)"), {"data": json.dumps(LIMITS)})
        db.add(Conversation(id=3, user_id=1, profile_id=1, title="八字", bazi_chart_snapshot=CHART))
        db.commit()
    return openings


def turn(db, key, cid=1):
    kind = 'liuyao' if cid == 2 else 'bazi'
    return reserve_turn(db, 1, f'{kind}_conv_{cid}', kind, key * 32, {'message': '事业如何？'})


def save(db, attempt, kind='chat'):
    r = attempt['reservation']
    save_completed_exchange(db, r['conversation_id'], 1, '事业如何？', ANSWER,
                            turn_reservation=r, quota_type=kind)


def test_daily_first_explicit_legacy_and_replay(daily):
    with daily() as db:
        save(db, turn(db, 'a'))
        assert turn(db, 'a')['reply'] == ANSWER
        q = quota.snapshot(db, 1, LIMITS)
        assert q['daily']['bazi_chat']['source'] == 'legacy_confirmation'
        assert q['legacy']['chat']['remaining'] == 1
        with pytest.raises(HTTPException) as exc:
            turn(db, 'b')
        assert exc.value.detail['code'] == 'LEGACY_CONFIRMATION'
        db.info['use_legacy'] = True
        save(db, turn(db, 'b'))
        assert turn(db, 'b')['reply'] == ANSWER
        assert quota.snapshot(db, 1, LIMITS)['legacy']['chat']['remaining'] == 0
        with pytest.raises(HTTPException) as exc:
            turn(db, 'c')
        assert exc.value.detail['code'] == 'DAILY_LIMIT'
        assert len(db.scalars(select(Message)).all()) == 4


def test_concurrent_last_slot_failure_and_retry(daily):
    def attempt(args):
        with daily() as db:
            try:
                return turn(db, *args)
            except HTTPException as exc:
                assert exc.detail['code'] == 'QUOTA_RESERVED'
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, [('a', 1), ('b', 3)]))
    assert outcomes.count(None) == 1
    r = next(o for o in outcomes if o)['reservation']
    with daily() as db:
        assert quota.snapshot(db, 1, LIMITS)['chat']['reserved'] == 1
        mark_failed(db, r)
        assert quota.snapshot(db, 1, LIMITS)['chat']['remaining'] == 1
        save(db, turn(db, r['request_key'][0], r['conversation_id']))
        assert quota.snapshot(db, 1, LIMITS)['chat']['used'] == 1


def test_rollback_does_not_charge(daily, monkeypatch):
    with daily() as db:
        r = turn(db, 'a')
        def fail():
            raise RuntimeError('commit failed')
        with monkeypatch.context() as m:
            m.setattr(db, 'commit', fail)
            with pytest.raises(RuntimeError):
                save(db, r)
        mark_failed(db, r['reservation'])
        assert quota.snapshot(db, 1, LIMITS)['chat']['remaining'] == 1
        assert not db.scalar(select(Message.id))


def test_midnight_original_business_day_and_replay(daily, monkeypatch):
    before = datetime(2026, 12, 23, 15, 59, 59)
    after = before + timedelta(seconds=2)
    assert quota.reset_at(quota.business_day(before)) == '2026-12-24T00:00:00+08:00'
    with daily() as db:
        with monkeypatch.context() as m:
            m.setattr(quota, 'business_day', lambda now: before.date())
            r = turn(db, 'a')
        mark_failed(db, r['reservation'])
        save(db, turn(db, 'a'))
        assert quota.snapshot(db, 1, LIMITS, before)['chat']['remaining'] == 0
        assert quota.snapshot(db, 1, LIMITS, after)['chat']['remaining'] == 1
        assert turn(db, 'a')['reply'] == ANSWER


def test_separate_liuyao_pools(daily):
    with daily() as db:
        save(db, open_hexagram(db, 1, 'test-hexagram'), 'liuyao_chat')
        assert open_hexagram(db, 1, 'test-hexagram')['state'] == 'succeeded'
        save(db, turn(db, 'a', 2), 'liuyao_chat')
        q = quota.snapshot(db, 1, LIMITS)
        assert q['daily']['liuyao_opening']['remaining'] == 0
        assert q['liuyao_chat']['remaining'] == 2
        assert q['chat']['remaining'] == q['legacy']['liuyao_chat']['remaining'] == 1


def test_profile_free_shared_and_one_recalculation(daily):
    with daily() as db:
        save(db, turn(db, 'a'))
        first = reserve_report(db, 1)
        finish(db, first['reservation'])
        assert reserve_opening(db, 1, ChatStartReq())['state'] == 'succeeded'
        for index in range(2):
            profile = db.get(UserProfile, 1)
            profile.ai_report = None
            profile.bazi_chart = {'mingpan': {**CHART, 'solar_date': f'1993-03-1{index} 07:00:00'}}
            db.commit()
            if not index:
                finish(db, reserve_report(db, 1)['reservation'])
            else:
                with pytest.raises(HTTPException) as exc:
                    reserve_report(db, 1)
                assert exc.value.detail['bucket'] == 'portrait'
        assert quota.snapshot(db, 1, LIMITS)['legacy']['chat']['remaining'] == 1


def test_unlimited_priority_and_no_implicit_grants(daily):
    with daily() as db:
        db.scalar(select(UserQuota).where(UserQuota.quota_type == 'chat')).total_quota = -1
        db.commit()
        save(db, turn(db, 'a'))
        q = quota.snapshot(db, 1, LIMITS)
        assert q['chat']['is_unlimited'] and q['daily']['bazi_chat']['remaining'] == 1
        db.execute(delete(UserQuota))
        db.commit()
        save(db, turn(db, 'b'))
        assert quota.snapshot(db, 1, LIMITS)['legacy']['chat']['remaining'] == 0
        assert not db.scalar(select(UserQuota.id))


def test_shadow_and_account_scope(daily):
    with daily() as db:
        db.execute(text('UPDATE app_config SET value_json=:v'), {'v': json.dumps({**LIMITS, "user_ids": [2]})})
        db.commit()
        assert quota.policy(db, 1) is None and quota.policy(db, 2)[1] == 5
        save(db, turn(db, 'a'))
        assert db.scalar(select(DailyUsage.source)) == 'shadow'
        assert quota.snapshot(db, 1, LIMITS)['legacy']['chat']['remaining'] == 0
        assert quota.snapshot(db, 1, LIMITS)['chat']['remaining'] == 1


@pytest.mark.parametrize('invalid', [True, -1, 10001, '1', 1.5])
def test_admin_rejects_invalid_limits(invalid):
    from app.routers.admin import ConfigSaveReq
    with pytest.raises(ValueError):
        ConfigSaveReq(key='daily_quota', value_json={**LIMITS, 'bazi_chat': invalid})


def test_exhausted_account_can_use_paid_pass_without_cross_charging(daily):
    from app.models.consultation import ConsultationPass
    from app.services import consultation_passes as paid
    with daily() as db:
        ConsultationPass.__table__.create(db.get_bind())
        db.add(ConsultationPass(id=1, order_id=11, conversation_id=1, user_id=1, status='ACTIVE',
            reply_limit=6, duration_hours=24, expires_at=datetime.utcnow() + timedelta(hours=1)))
        db.execute(delete(UserQuota))
        db.commit()
        first = turn(db, 'a')
        with pytest.raises(paid.ReadingError, match="生成"):
            paid.reserve(db, 1, 1, 1, 'paid', '解读')
        db.rollback()
        save(db, first)
        request_id = paid.reserve(db, 1, 1, 1, 'paid', '解读').id
        db.commit()
        with pytest.raises(HTTPException) as busy:
            turn(db, 'b')
        assert busy.value.status_code == 409
        assert paid.finish(db, request_id, ANSWER)
        db.commit()
        assert quota.snapshot(db, 1, LIMITS)['chat']['remaining'] == 0
        assert db.get(ConsultationPass, 1).replies_used == 1
        assert len(db.scalars(select(DailyUsage)).all()) == 1


def test_saving_identical_birth_details_does_not_clear_report(daily, monkeypatch):
    from app.services.profile_service import ProfileService
    from app.schemas.profile import ProfileUpdateRequest
    with daily() as db:
        profile = db.get(UserProfile, 1)
        profile.birth_longitude = 121.47
        profile.ai_report = '原画像'
        db.commit()
        monkeypatch.setattr(ProfileService, 'get_user_profile', staticmethod(lambda db, uid: profile))
        def unexpected(**kwargs):
            pytest.fail('unchanged birth information must not recalculate')
        monkeypatch.setattr(ProfileService, '_calculate_bazi_chart', staticmethod(unexpected))
        data = ProfileUpdateRequest(birth_date=profile.birth_date, gender=profile.gender, birth_location=profile.birth_location, birth_longitude=121.47)
        assert ProfileService.update_profile(db, 1, data).ai_report == '原画像'


def test_http_quota_contract_no_key_consent_and_anonymous_guard(daily, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.db import get_db_tx
    from app.deps import get_current_user, get_current_user_optional
    from app.routers import quota as quota_router, chat
    app = FastAPI()
    app.include_router(quota_router.router)
    app.include_router(chat.router)
    def session():
        with daily() as db:
            yield db
            db.commit()
    app.dependency_overrides[get_db_tx] = session
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    app.dependency_overrides[get_current_user_optional] = lambda: SimpleNamespace(id=1)
    def reply(cid, message, request, **kw):
        save_completed_exchange(kw['db'], 1, 1, message, ANSWER, turn_reservation=kw['turn_reservation'])
        return ANSWER
    monkeypatch.setattr(chat, 'send_chat', reply)
    with TestClient(app) as client:
        payload = {'conversation_id': 'bazi_conv_1', 'message': '详细分析未来三年事业'}
        assert client.post('/chat', json=payload).status_code == 200
        view = client.get('/quota/me/all').json()
        assert view['chat']['remaining'] == 0 and view['legacy']['chat']['remaining'] == 1
        assert view['resets_at'].endswith('T00:00:00+08:00')
        payload['request_key'] = 'b' * 32
        result = client.post('/chat', json=payload)
        assert result.status_code == 429 and result.json()['detail']['code'] == 'LEGACY_CONFIRMATION'
        assert client.post('/chat', json=payload, headers={'X-Use-Legacy':'1'}).status_code == 200
        assert client.post('/chat', json=payload).status_code == 200
        assert client.get('/quota/me/all').json()['legacy']['chat']['remaining'] == 0
        app.dependency_overrides[get_current_user_optional] = lambda: None
        payload.pop('request_key')
        assert client.post('/chat', json=payload).status_code == 401
        assert client.post('/chat/start', json={}).status_code == 401
