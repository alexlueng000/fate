from datetime import date
from hashlib import sha256
import json
from typing import Annotated, Literal

from pydantic import BaseModel, Field

# Lunar dates such as 1995-02-30 cannot pass through datetime.date.
DateText = Annotated[str, Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$")]
BirthDate = DateText | date


def original_date(chart: dict | None, stored: date | str) -> str:
    raw = chart or {}
    snapshot = raw.get("mingpan", raw)
    context = snapshot.get("birth_context") if isinstance(snapshot, dict) else None
    if isinstance(context, dict) and context.get("birth_date"):
        return context["birth_date"]
    return str(stored)


def chart_digest(chart: dict) -> str:
    return sha256(json.dumps(chart, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class PaipanIn(BaseModel):
    gender: Literal["男", "女"]
    calendar: Literal["gregorian", "lunar"] = "gregorian"
    birth_date: DateText
    birth_time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    birthplace: str = Field(min_length=1, max_length=100)
    city_id: int | None = None
    fold: Literal[0, 1] | None = None
    use_true_solar: bool = True
    equation_of_time: bool = False
    leap_month: bool = False


class StandaloneChart(BaseModel):
    inputs: PaipanIn
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
