from datetime import datetime

import pytest

from app.bazi_engine import BirthInput, CalculationOptions
from app.bazi_engine.calendar import adjust_birth_time, standard_meridian_for_birth


def test_shanghai_standard_meridian_is_120_degrees():
    birth = BirthInput(local_datetime="1993-03-09 07:00:00")

    assert standard_meridian_for_birth(birth) == 120


def test_longitude_correction_matches_existing_four_minutes_per_degree_rule():
    birth = BirthInput(
        local_datetime="1993-03-09 07:00:00",
        longitude=111.75,
    )

    result = adjust_birth_time(birth, CalculationOptions())

    assert result.longitude_correction_minutes == -33
    assert result.adjusted_datetime == datetime(1993, 3, 9, 6, 27)
    assert result.standard_meridian == 120
    assert result.warnings == []


def test_true_solar_time_can_be_disabled():
    birth = BirthInput(
        local_datetime="1993-03-09 07:00:00",
        longitude=111.75,
    )

    result = adjust_birth_time(
        birth,
        CalculationOptions(use_true_solar_time=False),
    )

    assert result.adjusted_datetime == birth.local_datetime
    assert result.longitude_correction_minutes == 0
    assert result.standard_meridian is None


def test_missing_longitude_is_explicitly_reported():
    birth = BirthInput(
        local_datetime="1993-03-09 07:00:00",
        birthplace="广东阳春",
    )

    result = adjust_birth_time(birth, CalculationOptions())

    assert result.adjusted_datetime == birth.local_datetime
    assert [warning.code for warning in result.warnings] == [
        "true_solar_time_not_applied"
    ]


# Independent reference in seconds from Swiss Ephemeris 2.10.03,
# swe.time_equ(swe.julday(year, month, day, 12)) * 86400, UTC.
@pytest.mark.parametrize("day,reference", [
    ("1800-01-15", -592.636), ("1805-09-15", 289.815), ("1900-03-15", -549.029),
    ("1995-06-15", -21.219), ("2000-01-01", -197.115), ("2024-02-11", -851.592),
    ("2024-03-20", -438.532), ("2024-11-03", 987.022), ("2199-12-15", 313.870),
])
def test_apparent_solar_time_against_ephemeris(day, reference):
    birth = BirthInput(local_datetime=day + " 12:00", timezone="UTC", longitude=0)
    result = adjust_birth_time(birth, CalculationOptions(equation_of_time=True))
    assert abs(result.equation_of_time_minutes * 60 - reference) <= 5
    assert (result.adjusted_datetime - birth.local_datetime).total_seconds() == round(result.equation_of_time_minutes * 60)


def test_apparent_solar_time_requires_location_and_supported_instant():
    options = CalculationOptions(equation_of_time=True)
    with pytest.raises(ValueError):
        adjust_birth_time(BirthInput(local_datetime="2000-01-01 12:00"), options)
    with pytest.raises(ValueError):
        adjust_birth_time(BirthInput(local_datetime="1799-01-01 12:00", longitude=120), options)
