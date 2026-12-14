import re
import json
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any, Dict, Optional, List

from fastapi import APIRouter, Depends, Query
from app.schemas.paipan import PaipanIn, chart_digest
import requests
from lunar_python import Solar, Lunar, LunarYear
from lunar_python.eightchar import Yun
from sqlalchemy.orm import Session
from ..db import get_db
from ..deps import get_current_user_or_401
# from ..security import get_current_user
from ..schemas_old import BaziComputeRequest, BaziComputeResponse
from ..services.bazi import compute_bazi_demo, bazi_fingerprint
from .. import models
from app.bazi_engine.cities import resolve_city, search_cities
from app.bazi_engine.calendar import adjust_birth_time, term_time
from app.bazi_engine.schemas import BirthInput, CalculationOptions
from app.models.chat import Conversation, Message
from app.models.profile import UserProfile
from app.bazi_engine.enrichment import enrich_chart
from app.core.logging import get_logger

logger = get_logger("bazi")

router = APIRouter(prefix="/bazi", tags=["bazi"])

WEEKDAYS_CN = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
STEM_ELEMENTS = {
    "甲": "wood",
    "乙": "wood",
    "丙": "fire",
    "丁": "fire",
    "戊": "earth",
    "己": "earth",
    "庚": "metal",
    "辛": "metal",
    "壬": "water",
    "癸": "water",
}
ELEMENT_CN = {
    "wood": "木",
    "fire": "火",
    "earth": "土",
    "metal": "金",
    "water": "水",
}

#========================================
# COZE版代码
#========================================


@router.get("/cities")
def cities(q: str = "", language: str = "zh-Hant"):
    return search_cities(q.strip()[:100], language)


def _split_ganzhi_to_list(gz: str) -> List[str]:
    """
    将 '癸酉' / '  壬子 ' / '' 等转成 ['癸','酉'] 或 []，并去除异常空格。
    lunar_python 的 getXxxInGanZhi() 返回的是字符串，例如 '癸酉'。
    """
    if gz is None:
        return []
    s = str(gz).strip().replace(" ", "")
    # 标准干支长度应为2（一个天干+一个地支）
    return [s[0], s[1]] if len(s) == 2 else []


def _build_today_lunar_info() -> Dict[str, Any]:
    today = datetime.now(ZoneInfo("Asia/Shanghai"))
    solar = Solar.fromYmdHms(today.year, today.month, today.day, today.hour, today.minute, today.second)
    lunar = solar.getLunar()

    lunar_month = lunar.getMonthInChinese()
    lunar_day = lunar.getDayInChinese()
    lunar_date = f"农历{lunar_month}月{lunar_day}"
    ganzhi = {
        "year": lunar.getYearInGanZhi(),
        "month": lunar.getMonthInGanZhi(),
        "day": lunar.getDayInGanZhi(),
    }
    weekday = WEEKDAYS_CN[today.weekday()]

    return {
        "solar_date": today.strftime("%Y-%m-%d"),
        "lunar_date": lunar_date,
        "ganzhi": ganzhi,
        "weekday": weekday,
        "display": f"{lunar_date} · {ganzhi['year']}年 {ganzhi['month']}月 {ganzhi['day']}日 · {weekday}",
    }


def _get_day_master_from_chart(chart: Optional[dict]) -> Optional[str]:
    if not chart:
        return None

    try:
        mingpan = chart.get("mingpan", chart)
        four_pillars = mingpan.get("four_pillars", {})
        day = four_pillars.get("day")
        if isinstance(day, list) and day:
            return str(day[0]) or None
        if isinstance(day, dict):
            for key in ("stem", "gan"):
                value = day.get(key)
                if isinstance(value, str) and value:
                    return value
    except Exception:
        return None

    return None


def _infer_recent_focus(db: Session, user_id: int) -> str:
    conversations = (
        db.query(Conversation)
        .filter(Conversation.user_id == user_id)
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        .limit(5)
        .all()
    )

    texts: List[str] = []
    for conv in conversations:
        task_context = conv.task_context or {}
        task_type = task_context.get("taskType") or task_context.get("task_type")
        title = task_context.get("title") or conv.title
        if task_type:
            texts.append(str(task_type))
        if title:
            texts.append(str(title))

        messages = (
            db.query(Message.content)
            .filter(Message.conversation_id == conv.id, Message.role == "user")
            .order_by(Message.id.desc())
            .limit(3)
            .all()
        )
        texts.extend(content for (content,) in messages if content)

    haystack = "\n".join(texts)
    if re.search(r"offer|工作|事业|跳槽|岗位|创业|合作|老板|同事|薪资|升职", haystack, re.I):
        return "career"
    if re.search(r"感情|关系|复合|分手|对象|伴侣|婚姻|恋爱|回复|暧昧", haystack):
        return "relationship"
    if re.search(r"财|钱|收入|投资|订单|客户|资源|预算|付款|回款", haystack):
        return "wealth"
    if re.search(r"房子|工位|搬家|居住|租房|办公室|风水|方位", haystack):
        return "space"
    return "rhythm"


def _build_reminder_payload(
    focus: str,
    lunar_info: Dict[str, Any],
    day_master: Optional[str],
) -> Dict[str, Any]:
    day_ganzhi = lunar_info["ganzhi"]["day"]
    day_stem = day_ganzhi[:1]
    day_element = STEM_ELEMENTS.get(day_stem)
    element_text = ELEMENT_CN.get(day_element, "")

    rules = {
        "career": {
            "theme": "机会与边界",
            "title": "事业与节奏",
            "suitable_actions": ["梳理岗位条件", "补充关键信息", "低压力沟通"],
            "caution_actions": ["立刻承诺", "情绪化拒绝", "忽略成本"],
            "reminder": "先把想要和能承受分开看。",
            "closing_sentence": "如果你正在看工作或合作，今天适合把条件问清楚，不急着给出最终答案。",
        },
        "relationship": {
            "theme": "关系与分寸",
            "title": "关系与节奏",
            "suitable_actions": ["观察实际行动", "温和表达需求", "放慢判断"],
            "caution_actions": ["逼问结果", "反复试探", "替对方下结论"],
            "reminder": "先看对方做了什么，再决定自己说多少。",
            "closing_sentence": "如果你正在处理关系问题，今天适合把话说轻一点，把观察放具体一点。",
        },
        "wealth": {
            "theme": "资源与选择",
            "title": "资源与节奏",
            "suitable_actions": ["核对钱款", "整理机会", "确认承诺"],
            "caution_actions": ["情绪化消费", "仓促投入", "一次定死"],
            "reminder": "先看资源怎么流动，再决定下一步。",
            "closing_sentence": "今天适合核对资源与承诺，不急着把选择一次定死。",
        },
        "space": {
            "theme": "环境与安定",
            "title": "空间与节奏",
            "suitable_actions": ["整理桌面", "观察动线", "确认实际需求"],
            "caution_actions": ["大幅改动", "冲动签约", "只看感觉"],
            "reminder": "先让环境服务现实需求。",
            "closing_sentence": "如果你正在看房子、工位或布局，今天适合先确认使用习惯，再做调整。",
        },
        "rhythm": {
            "theme": "先整理，再行动",
            "title": "节律与整理",
            "suitable_actions": ["梳理计划", "补充资料", "低压力沟通"],
            "caution_actions": ["冲动承诺", "情绪化判断", "一次定死"],
            "reminder": "先把乱的部分理顺，再决定下一步。",
            "closing_sentence": "今天不一定要推进很多，但适合先把心里乱的部分理顺。",
        },
    }
    base = rules.get(focus, rules["rhythm"]).copy()

    if day_master and day_element:
        base["basis"] = f"今日为{day_ganzhi}日，日干属{element_text}；结合你的日主与最近关注主题生成。"
    else:
        base["basis"] = f"今日为{day_ganzhi}日；结合最近关注主题生成。"

    return {
        **base,
        "focus": focus,
        "day_master": day_master,
        "day_ganzhi": day_ganzhi,
        "lunar_display": lunar_info["display"],
        "lunar": lunar_info,
    }


@router.get("/today_lunar")
def get_today_lunar():
    """Return today's lunar calendar summary using lunar-python."""
    return _build_today_lunar_info()


@router.get("/today_reminder")
def get_today_reminder(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_or_401),
):
    """Return a low-pressure daily reminder based on profile and recent focus."""
    from app.services.profile_service import ProfileService

    lunar_info = _build_today_lunar_info()
    profile = ProfileService.get_user_profile(db, user_id)
    day_master = _get_day_master_from_chart(profile.bazi_chart if profile else None)
    focus = _infer_recent_focus(db, user_id)
    return _build_reminder_payload(focus, lunar_info, day_master)

@router.get("/lunar-months")
def lunar_months(year: int = Query(ge=1000, le=9998)):
    return [
        {"month": m.getMonth(), "days": m.getDayCount(),
         "first": Solar.fromJulianDay(m.getFirstJulianDay()).toYmd()}
        for m in LunarYear.fromYear(year).getMonths() if m.getYear() == year
    ]


def calculate_times(body: PaipanIn):
    city = resolve_city(body.birthplace, body.city_id)
    if body.leap_month and body.calendar != "lunar":
        raise ValueError("只有農曆可選閏月。")
    year, month, day = map(int, body.birth_date.split("-"))
    hour, minute = map(int, body.birth_time.split(":"))
    if body.calendar == "lunar":
        number = -month if body.leap_month else month
        lunar_month = LunarYear.fromYear(year).getMonth(number)
        if not lunar_month or day > lunar_month.getDayCount():
            raise ValueError("農曆月份或日期不存在，請核對閏月與天數。")
        lunar = Lunar.fromYmdHms(year, number, day, hour, minute, 0)
        local = datetime.fromisoformat(lunar.getSolar().toYmdHms())
    else:
        local = datetime(year, month, day, hour, minute)
    birth = BirthInput(local_datetime=local, timezone=city["timezone"], fold=body.fold,
                       longitude=city["longitude"], latitude=city["latitude"])
    result = adjust_birth_time(birth, CalculationOptions(
        use_true_solar_time=body.use_true_solar, equation_of_time=body.equation_of_time,
    ))
    adjusted = result.adjusted_datetime
    branches = "子丑寅卯辰巳午未申酉戌亥"
    before = branches[(local.hour + 1) // 2 % 12]
    after = branches[(adjusted.hour + 1) // 2 % 12]
    warnings = []
    if adjusted.date() != local.date():
        warnings.append("校正後跨日，請核對排盤日期。")
    if before != after:
        warnings.append(f"校正後由{before}時變為{after}時。")
    metadata = {
        "time_correction_method": "longitude_only" if body.use_true_solar else "none",
        "warnings": warnings,
        "birth_context": {
            **city, "calendar": body.calendar, "leap_month": body.leap_month,
            "birth_date": body.birth_date, "birth_time": body.birth_time, "fold": body.fold,
            "local_time": local.isoformat(" "), "utc_time": result.instant.isoformat(),
            "offset_seconds": result.offset_seconds, "dst_seconds": result.dst_seconds,
            "correction_seconds": int((adjusted - local).total_seconds()),
        },
    }
    if body.equation_of_time:
        metadata["time_correction_method"] = "apparent_solar"
        metadata["birth_context"]["equation_seconds"] = round(result.equation_of_time_minutes * 60)
        # A few seconds of approximation can change the day or hour pillar.
        boundary = adjusted.minute * 60 + adjusted.second
        if ((adjusted.hour == 0 or adjusted.hour % 2) and boundary <= 5 or
                (adjusted.hour == 23 or adjusted.hour % 2 == 0) and boundary >= 3595):
            warnings.append("真太陽時接近換日或時辰邊界，數秒誤差可能影響命盤。")
    return adjusted, term_time(result), metadata


@router.post("/calc_paipan")
def preview_chart(body: PaipanIn):
    result = calc_bazi(body)
    if "mingpan" in result:
        result["chart_digest"] = chart_digest(result["mingpan"])
    return result


def calc_bazi(body: PaipanIn):
    try:
        dt_obj, reference, time_metadata = calculate_times(body)
        birthday_adjusted = dt_obj.isoformat(" ")
        terms = Solar.fromYmdHms(*reference.timetuple()[:6]).getLunar().getEightChar()
        # 转换函数始终返回公历时间；不得将校正后的时间再次按农历解释。
        solar = Solar.fromYmdHms(
            dt_obj.year, dt_obj.month, dt_obj.day,
            dt_obj.hour, dt_obj.minute, dt_obj.second,
        )
        lunar = solar.getLunar()

        # 3) 四柱（清洗成 ["干","支"]）
        # 注意：必须使用 EightChar 类来获取八字四柱，而不是 Lunar 类
        # - lunar.getXxxInGanZhi() 返回的是农历干支（以正月初一为年界，以农历月为月界）
        # - eightChar.getXxx() 返回的是八字干支（以立春为年界，以节气为月界）
        eight_char = lunar.getEightChar()
        four_pillars = {
            "year":  _split_ganzhi_to_list(terms.getYear()),
            "month": _split_ganzhi_to_list(terms.getMonth()),
            "day":   _split_ganzhi_to_list(eight_char.getDay()),
            "hour":  _split_ganzhi_to_list(eight_char.getTime()),
        }

        # 4) 大运（复用上面已获取的 eight_char）
        gender_code = 1 if str(body.gender).strip() == "男" else 0
        yun = Yun(terms, gender_code)

        dayun_list = []
        for du in yun.getDaYun():
            pillar_list = _split_ganzhi_to_list(du.getGanZhi())
            dayun_list.append({
                "age": du.getStartAge(),
                "start_year": du.getStartYear(),
                "pillar": pillar_list  # 若库返回异常或空，会是 []
            })

        logger.info("calc_paipan_completed")

        # 5) 返回同结构（含真太阳时校正后的公历日期，供 AI 直接引用）
        return enrich_chart({
            "mingpan": {
                "gender": body.gender,
                "four_pillars": four_pillars,
                "dayun": dayun_list,
                "solar_date": birthday_adjusted,
                "calculation_version": "overseas-2.3" if body.equation_of_time else "overseas-2.2",
                **time_metadata,
            }
        })
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception:
        logger.error("calc_paipan_error")
        return {"error": "無法排盤，請核對出生日期與時間。"}
