"""Pure time adjustments used before Four Pillars calculation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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


def adjust_birth_time(birth: BirthInput, options: CalculationOptions) -> TimeAdjustment:
    """Use the actual UTC instant, including historical and seasonal offsets."""
    if options.equation_of_time:
        raise NotImplementedError("equation_of_time requires independently verified ephemeris")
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
    result.adjusted_datetime = birth.local_datetime + timedelta(seconds=round(delta * 240) - dst)
    return result


def term_time(adjustment: TimeAdjustment) -> datetime:
    """lunar-python expresses solar-term boundaries in UTC+08."""
    return (adjustment.instant + timedelta(hours=8)).replace(tzinfo=None)
