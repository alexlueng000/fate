from datetime import datetime, timedelta

import pytest

from app.bazi_engine.calendar import adjust_birth_time
from app.bazi_engine.cities import resolve_city, search_cities
from app.bazi_engine.schemas import BirthInput, CalculationOptions


def adjust(wall, zone="America/New_York", lng=-75, fold=None, mean=True):
    birth = BirthInput(local_datetime=wall, timezone=zone, longitude=lng, fold=fold)
    return adjust_birth_time(birth, CalculationOptions(use_true_solar_time=mean))


@pytest.mark.parametrize("name,uid", [
    ("臺北", 1668341), ("台北市", 1668341), ("Taipei", 1668341),
    ("香港", 1819729), ("澳门", 1821274), ("吉隆坡", 1735161), ("纽约", 5128581),
])
def test_city_aliases(name, uid):
    city = search_cities(name)[0]
    assert city["city_id"] == uid
    assert resolve_city(city["label"], uid) == city


def test_ambiguous_and_mismatched_city():
    with pytest.raises(ValueError):
        resolve_city("London")
    with pytest.raises(ValueError):
        resolve_city("Taipei", 1880252)


def test_dst_gap_and_fold():
    with pytest.raises(ValueError, match="不存在"):
        adjust("2024-03-10 02:30")
    with pytest.raises(ValueError, match="重複"):
        adjust("2024-11-03 01:30", mean=False)
    first = adjust("2024-11-03 01:30", fold=0)
    second = adjust("2024-11-03 01:30", fold=1)
    assert second.instant - first.instant == timedelta(hours=1)
    assert first.adjusted_datetime.hour == 0
    assert second.adjusted_datetime.hour == 1


@pytest.mark.parametrize("zone,lng,wall,expected", [
    ("Asia/Singapore", 103.85, "1995-08-16 12:00", "1995-08-16 10:55:24"),
    ("Asia/Hong_Kong", 114, "2000-01-01 00:10", "1999-12-31 23:46"),
    ("Asia/Taipei", 121.5, "1979-07-01 12:00", "1979-07-01 11:06"),
    ("Asia/Kathmandu", 85, "2020-01-01 12:00", "2020-01-01 11:55"),
    ("Australia/Sydney", 151, "2024-01-01 12:00", "2024-01-01 11:04"),
    ("Pacific/Kiritimati", -157.5, "2024-01-01 12:00", "2024-01-01 11:30"),
])
def test_local_mean(zone, lng, wall, expected):
    assert adjust(wall, zone, lng).adjusted_datetime == datetime.fromisoformat(expected)
    assert adjust(wall, zone, lng, mean=False).adjusted_datetime == datetime.fromisoformat(wall)


def test_lichun_uses_same_instant_across_cities():
    from app.routers.bazi import PaipanIn, calc_bazi
    def chart(city, clock):
        return calc_bazi(PaipanIn(gender="男", birth_date="2024-02-04", birth_time=clock,
                                  birthplace=city))["mingpan"]
    before = chart("Singapore", "16:20")
    after = chart("Singapore", "16:30")
    ny = chart("New York City", "03:30")
    assert before["four_pillars"]["year"] == ["癸", "卯"]
    assert after["four_pillars"]["year"] == ["甲", "辰"]
    for pillar in ("year", "month"):
        assert after["four_pillars"][pillar] == ny["four_pillars"][pillar]
    assert ny["dayun"] == after["dayun"]
    assert after["four_pillars"]["hour"] != ny["four_pillars"]["hour"]


def test_rollout_filter(monkeypatch):
    monkeypatch.setenv("BAZI_ALLOWED_TIMEZONES", "Asia/Taipei,Asia/Macau")
    assert search_cities("Singapore") == []
    assert resolve_city("Taipei")["timezone"] == "Asia/Taipei"
    with pytest.raises(ValueError, match="暫未開放"):
        resolve_city("Singapore")


def test_profile_snapshot_and_failed_update(monkeypatch):
    from unittest.mock import Mock
    from app.schemas.profile import ProfileCreateRequest, ProfileUpdateRequest
    from app.services.profile_service import ProfileService
    db = Mock()
    monkeypatch.setattr(ProfileService, "get_user_profile", lambda *_: None)
    request = ProfileCreateRequest(gender="male", birth_date="2024-01-01", birth_time="12:00",
                                   birth_location="Singapore", use_true_solar=False)
    profile = ProfileService.create_profile(db, 1, request)
    snapshot = profile.bazi_chart
    assert snapshot["mingpan"]["solar_date"] == "2024-01-01 12:00:00"
    assert snapshot["mingpan"]["birth_context"]["timezone"] == "Asia/Singapore"
    monkeypatch.setattr(ProfileService, "get_user_profile", lambda *_: profile)
    db.reset_mock()
    with pytest.raises(ValueError):
        ProfileService.update_profile(db, 1, ProfileUpdateRequest(birth_location="London"))
    assert profile.bazi_chart is snapshot
    assert profile.birth_location == "Singapore"
    db.commit.assert_not_called()
    ProfileService.update_profile(db, 1, ProfileUpdateRequest(use_true_solar=True))
    assert profile.bazi_chart["mingpan"]["solar_date"].endswith("10:55:24")


def test_guest_invalid_time_before_insert(monkeypatch):
    from unittest.mock import Mock
    from fastapi import HTTPException
    from app.routers import guest_analysis as guest
    db = Mock()
    monkeypatch.setattr(guest, "_ensure_guest_quota", lambda *_: None)
    data = guest.GuestAnalysisStartRequest(guest_session_id="test-visitor", gender="male",
        birth_location="New York", birth_date="2024-03-10", birth_time="02:30")
    with pytest.raises(HTTPException) as error:
        guest.start_guest_analysis(data, Mock(), db)
    assert error.value.status_code == 400
    db.add.assert_not_called()
    db.commit.assert_not_called()
