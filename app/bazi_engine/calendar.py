"""Pure time adjustments used before Four Pillars calculation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import atan2, cos, degrees, radians, sin
from zoneinfo import ZoneInfo

from pydantic import Field

from .schemas import (
    BirthInput,
    CalculationOptions,
    CalculationWarning,
    StrictModel,
)


class TimeAdjustment(StrictModel):
    adjusted_datetime: datetime
    longitude_correction_minutes: float = 0.0
    equation_of_time_minutes: float = 0.0
    standard_meridian: float | None = None
    instant: datetime
    offset_seconds: int
    dst_seconds: int
    warnings: list[CalculationWarning] = Field(default_factory=list)


def resolve_local(birth: BirthInput) -> datetime:
    zone = ZoneInfo(birth.timezone)
    wall = birth.local_datetime
    choices = {}
    for fold in (0, 1):
        local = wall.replace(tzinfo=zone, fold=fold)
        back = local.astimezone(timezone.utc).astimezone(zone)
        if back.replace(tzinfo=None) == wall and back.fold == fold:
            choices[fold] = local
    if not choices:
        raise ValueError("出生地當日調整時鐘，這個時間不存在，請核對出生時間。")
    if len(choices) == 2 and birth.fold is None:
        raise ValueError("出生時間重複，請選擇時鐘回撥前（第一次）或回撥後（第二次）。")
    return choices[birth.fold or 0] if len(choices) == 2 else choices[0]


def standard_meridian_for_birth(birth: BirthInput) -> float:
    local = resolve_local(birth)
    return (local.utcoffset() - (local.dst() or timedelta())).total_seconds() / 240


def equation_seconds(instant: datetime) -> int:
    """Apparent minus mean solar time, rounded to the nearest second.

    US Naval Observatory approximation https://aa.usno.navy.mil/faq/sun_approx
    Use the physical instant, never the longitude-adjusted wall clock.
    """
    if instant.tzinfo is None or not 1800 <= instant.astimezone(timezone.utc).year <= 2199:
        raise ValueError("真太陽時目前支援 1800 至 2199 年（UTC）。")
    days = (instant - datetime(2000, 1, 1, 12, tzinfo=timezone.utc)).total_seconds() / 86400
    anomaly = radians((357.529 + 0.98560028 * days) % 360)
    mean = (280.459 + 0.98564736 * days) % 360
    apparent = radians(mean + 1.915 * sin(anomaly) + 0.020 * sin(2 * anomaly))
    obliquity = radians(23.439 - 0.00000036 * days)
    ascension = degrees(atan2(cos(obliquity) * sin(apparent), cos(apparent)))
    return round(((mean - ascension + 180) % 360 - 180) * 240)


def adjust_birth_time(birth: BirthInput, options: CalculationOptions) -> TimeAdjustment:
    """Use the actual UTC instant, including historical and seasonal offsets."""
    if options.equation_of_time and (not options.use_true_solar_time or birth.longitude is None):
        raise ValueError("真太陽時需要出生地經度與經度校正。")
    local = resolve_local(birth)
    instant = local.astimezone(timezone.utc)
    offset = int(local.utcoffset().total_seconds())
    dst = int((local.dst() or timedelta()).total_seconds())
    result = TimeAdjustment(adjusted_datetime=birth.local_datetime, instant=instant,
                            offset_seconds=offset, dst_seconds=dst)
    if not options.use_true_solar_time:
        return result
    result.standard_meridian = (offset - dst) / 240
    if birth.longitude is None:
        result.warnings.append(CalculationWarning(
            code="true_solar_time_not_applied", field="birth.longitude",
            message="Missing longitude. Local clock time retained.",
        ))
        return result
    # Wrap the longitude at the date line relative to local standard time.
    delta = (birth.longitude - result.standard_meridian + 180) % 360 - 180
    result.longitude_correction_minutes = delta * 4
    equation = equation_seconds(instant) if options.equation_of_time else 0
    result.equation_of_time_minutes = equation / 60
    result.adjusted_datetime = birth.local_datetime + timedelta(seconds=round(delta * 240) - dst + equation)
    return result


def term_time(adjustment: TimeAdjustment) -> datetime:
    """lunar-python expresses solar-term boundaries in UTC+08."""
    return (adjustment.instant + timedelta(hours=8)).replace(tzinfo=None)
