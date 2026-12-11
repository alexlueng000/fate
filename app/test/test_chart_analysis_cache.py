from datetime import date, time, datetime, timedelta
import json
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from app.models.profile import UserProfile
from app.models.chart_analysis import ChartAnalysis
from app.services.chart_analysis import prepare
from app.test.bazi_engine.test_interpretation import CHART


@pytest.fixture
def db():
    engine = create_engine('sqlite://')
    UserProfile.__table__.create(engine)
    ChartAnalysis.__table__.create(engine)
    with Session(engine) as session:
        session.execute(text('CREATE TABLE app_config (cfg_key TEXT, version INT, value_json TEXT, is_active INT)'))
        session.execute(text('INSERT INTO app_config VALUES (:key, 1, :value, 1)'), {'key': 'chart_analysis_prompt', 'value': json.dumps({'content': 'test'})})
        session.add(UserProfile(id=1, user_id=1, gender='male', calendar_type='solar', birth_date=date(1993, 3, 9), birth_time=time(7, 30), birth_location='test', bazi_chart=CHART))
        session.commit()
        yield session


def test_read_does_not_generate_and_duplicate_post_reuses_job(db):
    assert prepare(db, 1)[0]['state'] == 'idle'
    first, reservation = prepare(db, 1, True)
    assert first['state'] == 'pending' and reservation
    assert prepare(db, 1, True)[1] is None
    job = db.get(ChartAnalysis, reservation['id'])
    job.state = 'succeeded'; job.result = {'summary': 'cached'}
    db.commit()
    assert prepare(db, 1, True)[0]['result'] == {'summary': 'cached'}


def test_chart_change_and_prompt_change_invalidate_cache(db):
    first, _ = prepare(db, 1, True)
    profile = db.get(UserProfile, 1)
    profile.bazi_chart = {**CHART, 'solar_date': '1993-03-09 07:00:00'}
    db.commit()
    second, _ = prepare(db, 1)
    assert second['state'] == 'idle' and first['fingerprint'] != second['fingerprint']
    db.execute(text('UPDATE app_config SET value_json=:v'), {'v': json.dumps({'content': 'changed'})}); db.commit()
    assert prepare(db, 1)[0]['version'] != second['version']


def test_expired_worker_can_be_retried_with_new_token(db):
    _, first = prepare(db, 1, True)
    job = db.get(ChartAnalysis, first['id'])
    job.lease_until = datetime.utcnow() - timedelta(seconds=1)
    job.updated_at = datetime.utcnow() - timedelta(minutes=31)
    db.commit()
    assert prepare(db, 1)[0]['state'] == 'failed'
    _, second = prepare(db, 1, True)
    assert first['token'] != second['token']


def test_other_user_cannot_read_profile(db):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc: prepare(db, 99)
    assert exc.value.status_code == 400


def test_worker_validates_result_and_fences_old_attempt(db, monkeypatch):
    import sys
    from types import SimpleNamespace
    from sqlalchemy.orm import sessionmaker
    from app.services.chart_analysis import run_analysis
    from app.test.bazi_engine.test_interpretation import result
    import app.db
    monkeypatch.setattr(app.db, 'SessionLocal', sessionmaker(bind=db.bind))
    monkeypatch.setitem(sys.modules, 'app.chat.deepseek_client', SimpleNamespace(
        set_caller=lambda _: None, call_deepseek=lambda *args, **kwargs: json.dumps(result())))
    monkeypatch.setitem(sys.modules, 'app.core.logging', SimpleNamespace(get_logger=lambda _: SimpleNamespace(warning=lambda *a, **k: None)))
    _, reservation = prepare(db, 1, True)
    stale = {**reservation, 'token': 'not-the-reserved-token'}
    run_analysis(stale)
    db.expire_all()
    assert db.get(ChartAnalysis, reservation['id']).state == 'pending'
    run_analysis(reservation)
    db.expire_all()
    assert db.get(ChartAnalysis, reservation['id']).state == 'succeeded'
    assert prepare(db, 1)[0]['result']['strength']['uncertain'] is True


@pytest.mark.parametrize('response, error_type, location', [
    ('invalid json', 'json_invalid', ()),
    ('{}', 'missing', ('strength',)),
])
def test_worker_rejects_invalid_json_without_caching_success(db, monkeypatch, response, error_type, location):
    import sys
    from types import SimpleNamespace
    from sqlalchemy.orm import sessionmaker
    from app.services.chart_analysis import run_analysis
    import app.db
    monkeypatch.setattr(app.db, 'SessionLocal', sessionmaker(bind=db.bind))
    monkeypatch.setitem(sys.modules, 'app.chat.deepseek_client', SimpleNamespace(
        set_caller=lambda _: None, call_deepseek=lambda *args, **kwargs: response))
    logs = []
    monkeypatch.setitem(sys.modules, 'app.core.logging', SimpleNamespace(
        get_logger=lambda _: SimpleNamespace(error=lambda event, **fields: logs.append((event, fields)))))
    _, reservation = prepare(db, 1, True)
    run_analysis(reservation)
    db.expire_all()
    job = db.get(ChartAnalysis, reservation['id'])
    assert job.state == 'failed' and job.result is None
    event, fields = logs[0]
    assert event == 'analysis_validation_failed'
    assert fields['job_id'] == reservation['id']
    assert fields['model'] == reservation['model']
    assert any(error['type'] == error_type and error['loc'] == location for error in fields['errors'])
    assert all('input' not in error and 'ctx' not in error for error in fields['errors'])
    assert len(logs) == 2
    assert [fields['attempt'] for _, fields in logs] == [1, 2]


def test_worker_corrects_invalid_strength_once(db, monkeypatch):
    import sys
    from types import SimpleNamespace
    from sqlalchemy.orm import sessionmaker
    from app.services.chart_analysis import run_analysis
    from app.test.bazi_engine.test_interpretation import result
    import app.db

    invalid = result()
    invalid['strength'] = {'label': '强弱未知标签', 'basis': ['test'], 'uncertain': False}
    calls, logs = [], []

    def generate(messages, **kwargs):
        calls.append(list(messages))
        return json.dumps(invalid if len(calls) == 1 else result(), ensure_ascii=False)

    monkeypatch.setattr(app.db, 'SessionLocal', sessionmaker(bind=db.bind))
    monkeypatch.setitem(sys.modules, 'app.chat.deepseek_client', SimpleNamespace(
        set_caller=lambda _: None, call_deepseek=generate))
    monkeypatch.setitem(sys.modules, 'app.core.logging', SimpleNamespace(
        get_logger=lambda _: SimpleNamespace(error=lambda event, **fields: logs.append((event, fields)))))
    _, reservation = prepare(db, 1, True)
    run_analysis(reservation)
    db.expire_all()
    job = db.get(ChartAnalysis, reservation['id'])
    assert job.state == 'succeeded'
    assert job.result['strength']['label'] == '无法确定'
    assert len(calls) == 2
    assert calls[1][-2]['role'] == 'assistant'
    assert 'literal_error' in calls[1][-1]['content']
    assert logs[0][1]['strength_label'] == '强弱未知标签'


def test_worker_logs_generation_failure(db, monkeypatch):
    import sys
    from types import SimpleNamespace
    from sqlalchemy.orm import sessionmaker
    from app.services.chart_analysis import run_analysis
    import app.db

    def fail_generation(*args, **kwargs):
        raise RuntimeError('upstream unavailable')

    logs = []
    monkeypatch.setattr(app.db, 'SessionLocal', sessionmaker(bind=db.bind))
    monkeypatch.setitem(sys.modules, 'app.chat.deepseek_client', SimpleNamespace(
        set_caller=lambda _: None, call_deepseek=fail_generation))
    monkeypatch.setitem(sys.modules, 'app.core.logging', SimpleNamespace(
        get_logger=lambda _: SimpleNamespace(error=lambda event, **fields: logs.append((event, fields)))))
    _, reservation = prepare(db, 1, True)
    run_analysis(reservation)
    db.expire_all()
    job = db.get(ChartAnalysis, reservation['id'])
    assert job.state == 'failed' and job.result is None
    assert logs == [('analysis_generation_failed', {
        'job_id': reservation['id'], 'model': reservation['model'],
        'error_type': 'RuntimeError', 'error': 'upstream unavailable',
    })]
