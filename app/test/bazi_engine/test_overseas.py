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


def test_lunar_months_and_invalid_days():
    from app.routers.bazi import lunar_months, PaipanIn, calc_bazi
    months = {m["month"]: m for m in lunar_months(2023)}
    assert months[2]["days"] == 30
    assert months[-2] == {"month": -2, "days": 29, "first": "2023-03-22"}
    for value in ("2023-02-30", "2023-03-01"):
        assert "error" in calc_bazi(PaipanIn(gender="男", birth_date=value, calendar="lunar",
            leap_month=True, birth_time="12:00", birthplace="Singapore"))


def test_lunar_profile_roundtrip_and_recalculation(monkeypatch):
    from unittest.mock import Mock
    from app.schemas.profile import ProfileCreateRequest, ProfileUpdateRequest
    from app.services.profile_service import ProfileService
    db = Mock()
    monkeypatch.setattr(ProfileService, "get_user_profile", lambda *_: None)
    data = ProfileCreateRequest(gender="male", calendar_type="lunar", birth_date="1995-02-30",
                                birth_time="00:10", birth_location="Singapore")
    profile = ProfileService.create_profile(db, 1, data)
    assert profile.birth_date.isoformat() == "1995-03-30"
    assert profile.input_birth_date == "1995-02-30"
    monkeypatch.setattr(ProfileService, "get_user_profile", lambda *_: profile)
    profile.ai_report = "existing"
    ProfileService.update_profile(db, 1, ProfileUpdateRequest(birth_date="1995-02-30"))
    assert profile.ai_report == "existing"
    ProfileService.update_profile(db, 1, ProfileUpdateRequest(birth_time="12:10"))
    assert profile.ai_report is None
    assert profile.input_birth_date == "1995-02-30"
    assert profile.bazi_chart["mingpan"]["birth_context"]["local_time"] == "1995-03-30 12:10:00"
    with pytest.raises(ValueError):
        ProfileService.update_profile(db, 1, ProfileUpdateRequest(calendar_type="solar"))
    assert profile.input_birth_date == "1995-02-30"


def test_guest_lunar_date_roundtrip(monkeypatch):
    from unittest.mock import Mock
    from app.routers import guest_analysis as guest
    monkeypatch.setattr(guest, "_ensure_guest_quota", lambda *_: None)
    monkeypatch.setattr(guest, "call_deepseek", lambda *args, **kwargs: '{"overview":"ok"}')
    data = guest.GuestAnalysisStartRequest(guest_session_id="guest-lunar", gender="male",
        calendar_type="lunar", birth_date="1995-02-30", birth_time="12:00", birth_location="Taipei")
    analysis = guest.start_guest_analysis(data, Mock(client=None, headers={}), Mock())
    analysis.created_at = analysis.updated_at = datetime.utcnow()
    assert analysis.birth_date.isoformat() == "1995-03-30"
    assert guest.GuestAnalysisResponse.model_validate(analysis).birth_date == "1995-02-30"


@pytest.mark.parametrize("query,uid,label", [
    ("台湾台北", 1668341, "臺北市 · 臺灣"),
    ("臺灣 臺北市", 1668341, "臺北市 · 臺灣"),
    ("Taipei, Taiwan", 1668341, "臺北市 · 臺灣"),
    ("广东阳春", 1814786, "陽春 · 廣東省 · 中國"),
    ("中國廣東省陽春市", 1814786, "陽春 · 廣東省 · 中國"),
    ("Guangdong Yangchun", 1814786, "陽春 · 廣東省 · 中國"),
    ("London, Canada", 6058560, "倫敦 · 安大略省 · 加拿大"),
    ("英國倫敦", 2643743, "倫敦 · 英格蘭 · 英國"),
    ("加拿大温哥华", 6173331, "溫哥華 · 不列顛哥倫比亞省 · 加拿大"),
    ("美国纽约", 5128581, "紐約 · 紐約州 · 美國"),
])
def test_region_and_city_round_trip(query, uid, label):
    hit = search_cities(query)[0]
    assert (hit["city_id"], hit["label"]) == (uid, label)
    assert resolve_city(query, uid) == resolve_city(label, uid) == hit


def test_search_language_filters_and_legacy_labels(monkeypatch):
    hit = search_cities("廣東陽春", "zh-Hans")[0]
    assert hit["label"] == "阳春 · 广东省 · 中国"
    assert resolve_city(hit["label"], hit["city_id"]) == hit
    assert resolve_city("臺北 Taipei · TW 04", 1668341)["timezone"] == "Asia/Taipei"
    assert resolve_city("Yangchun · CN 30", 1814786)["longitude"] == hit["longitude"]
    with pytest.raises(ValueError):
        resolve_city("加拿大伦敦", 2643743)
    monkeypatch.setenv("BAZI_ALLOWED_TIMEZONES", "Asia/Taipei")
    assert search_cities("廣東陽春") == []
    assert {c["timezone"] for c in search_cities("")} == {"Asia/Taipei"}


def test_three_modes_cross_midnight_without_changing_solar_terms():
    from app.routers.bazi import PaipanIn, calc_bazi
    inputs = dict(gender="男", birthplace="臺灣台北", birth_date="2024-02-11", birth_time="00:05")
    def run(**options):
        return calc_bazi(PaipanIn(**inputs, **options))["mingpan"]
    clock, mean, apparent = run(use_true_solar=False), run(), run(equation_of_time=True)
    assert clock["solar_date"] == "2024-02-11 00:05:00"
    assert mean["solar_date"] == "2024-02-11 00:11:06"
    assert apparent["solar_date"] == "2024-02-10 23:56:54"
    assert apparent["time_correction_method"] == "apparent_solar"
    assert any("跨日" in w for w in apparent["warnings"])
    assert apparent["birth_context"]["equation_seconds"] == -852
    assert apparent["birth_context"]["correction_seconds"] == -486
    assert mean["dayun"] == apparent["dayun"] == clock["dayun"]
    assert "error" in calc_bazi(PaipanIn(**inputs, use_true_solar=False, equation_of_time=True))


def test_apparent_profile_retains_mode_on_edit(monkeypatch):
    from unittest.mock import Mock
    from app.schemas.profile import ProfileCreateRequest, ProfileUpdateRequest
    from app.services.profile_service import ProfileService
    db = Mock()
    monkeypatch.setattr(ProfileService, "get_user_profile", lambda *_: None)
    data = ProfileCreateRequest(gender="female", birth_location="New York City", birth_date="2024-11-03",
                                birth_time="01:30", fold=1, equation_of_time=True)
    profile = ProfileService.create_profile(db, 1, data)
    monkeypatch.setattr(ProfileService, "get_user_profile", lambda *_: profile)
    ProfileService.update_profile(db, 1, ProfileUpdateRequest(gender="male"))
    chart = profile.bazi_chart["mingpan"]
    assert chart["time_correction_method"] == "apparent_solar"
    assert chart["birth_context"]["fold"] == 1
    ProfileService.update_profile(db, 1, ProfileUpdateRequest(use_true_solar=False))
    assert profile.bazi_chart["mingpan"]["time_correction_method"] == "none"


def test_catalog_labels_are_distinct_and_can_be_submitted():
    from app.bazi_engine.cities import catalog
    rows, _ = catalog()
    for language in (0, 1):
        labels = {row.labels[language] for row in rows.values()}
        assert len(labels) == len(rows)
        assert all(0 < len(label) <= 100 for label in labels)
    for city in search_cities("城关镇"):
        assert resolve_city(city["label"], city["city_id"]) == city


def test_apparent_solar_provider_and_router_agree():
    from app.bazi_engine import build_chart
    from app.routers.bazi import calc_bazi, PaipanIn
    city = resolve_city("Taipei")
    birth = BirthInput(local_datetime="2024-02-11 01:07", timezone=city["timezone"], longitude=city["longitude"])
    chart = build_chart(birth, "女", options=CalculationOptions(equation_of_time=True))
    result = calc_bazi(PaipanIn(gender="女", birth_date="2024-02-11", birth_time="01:07",
                                birthplace="Taipei", equation_of_time=True))["mingpan"]
    assert chart.metadata.version.value == "bazi-engine-2.3"
    assert chart.adjusted_datetime.isoformat(" ") == result["solar_date"] == "2024-02-11 00:58:54"
    assert result["four_pillars"]["hour"][1] == chart.four_pillars.hour.branch == "子"
