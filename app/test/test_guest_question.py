"""Guest questions must use the existing chart, quota and result record."""
import json
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.routers import guest_analysis as guest
from app.schemas.guest_analysis import GuestAnalysisStartRequest


def request_data(**options):
    return GuestAnalysisStartRequest(
        guest_session_id="guest-session", gender="female", birth_date="1995-08-16",
        birth_time="10:30:00", birth_location="杭州", **options,
    )


@pytest.fixture()
def start(monkeypatch):
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = None
    monkeypatch.setattr(guest.ProfileService, "_calculate_bazi_chart", Mock(return_value={"mingpan": {}}))
    model = Mock()
    monkeypatch.setattr(guest, "call_deepseek", model)
    request = Mock(headers={}, client=None)
    return lambda data: guest.start_guest_analysis(data, request, db), model, db


def test_question_is_user_data_and_preserved(start):
    run, model, _ = start
    model.return_value = json.dumps({"overview": "概览", "question": "改写", "answer": "先了解岗位。"})
    result = run(request_data(question="  适合转岗吗？ "))
    system, user = model.call_args.args[0]
    assert "适合转岗吗" not in system["content"]
    assert json.loads(user["content"].split("\n", 1)[1])["question"] == "适合转岗吗？"
    assert result.analysis_result == {"overview": "概览", "question": "适合转岗吗？", "answer": "先了解岗位。"}


def test_original_analysis_still_works(start):
    run, model, _ = start
    model.return_value = '{"overview":"原有分析"}'
    assert run(request_data()).analysis_result == {"overview": "原有分析"}


def test_question_respects_quota(start):
    run, model, db = start
    db.query.return_value.filter.return_value.first.return_value = object()
    with pytest.raises(HTTPException) as error:
        run(request_data(question="适合转岗吗？"))
    assert error.value.status_code == 429
    model.assert_not_called()


def test_incomplete_answer_does_not_count_as_success(start):
    run, model, db = start
    model.return_value = '{"overview":"缺少回答"}'
    with pytest.raises(HTTPException) as error:
        run(request_data(question="适合转岗吗？"))
    assert error.value.status_code == 502
    assert db.add.call_args.args[0].status == "failed"


def test_question_limit():
    with pytest.raises(ValidationError):
        request_data(question="问" * 1001)
