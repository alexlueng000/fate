"""Shanghai calendar-day allowances. Caller owns the transaction.

The conversation (when present) and account locks serialize allocations.
No lock survives the reservation commit. A completed allocation is independent
of conversation deletion. The legacy ledger remains the source for old grants.
"""
import json
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import inspect, or_, select, text

from app.models.daily_usage import DailyUsage
from app.models.quota import UserQuota
from app.models.user import User
from app.services.quota import QuotaService

SHANGHAI = ZoneInfo("Asia/Shanghai")
KEY = "daily_quota"
BUCKETS = {"bazi_chat": "chat", "liuyao_opening": "liuyao_chat", "liuyao_followup": "liuyao_chat"}
LABELS = {"bazi_chat": "八字对话", "liuyao_opening": "六爻首次解读", "liuyao_followup": "六爻追问"}


def validate_limits(data):
    if not isinstance(data, dict) or set(data) - {"user_ids"} != set(BUCKETS) or any(
        type(n) is not int or not 0 <= n <= 10000 for n in (data[k] for k in BUCKETS)
    ):
        raise ValueError("请为八字、六爻首解和六爻追问分别设置 0 到 10000 的整数")
    ids = data.get("user_ids")
    if ids is not None and (not isinstance(ids, list) or len(ids) > 1000 or
                            any(type(i) is not int or i <= 0 for i in ids)):
        raise ValueError("试用账户应为最多 1000 个正整数 ID")
    return data


def policy(db, uid=None):
    # The migration installs the activation record last. Older databases keep
    # the legacy policy until then. Standalone SQLite fixtures may lack config.
    if db.get_bind().dialect.name != "mysql" and not inspect(db.connection()).has_table("app_config"):
        return None
    row = db.execute(text("SELECT value_json,version FROM app_config WHERE cfg_key=:k AND is_active=1 "
                          "ORDER BY version DESC LIMIT 1"), {"k": KEY}).first()
    if not row:
        return None
    try:
        data = validate_limits(json.loads(row[0]) if isinstance(row[0], str) else row[0])
        ids = data.get("user_ids")
        if uid is not None and ids is not None and uid not in ids:
            return None
        return data, row[1]
    except (TypeError, ValueError) as exc:
        raise HTTPException(503, "每日次数配置暂不可用，请稍后再试。") from exc


def business_day(now):
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(SHANGHAI).date()


def reset_at(day):
    return datetime.combine(day + timedelta(days=1), time.min, SHANGHAI).isoformat()


def legacy(db, uid, kind, *, lock=False):
    query = select(UserQuota).where(UserQuota.user_id == uid, UserQuota.quota_type == kind)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(query)
    if row and lock:
        QuotaService.reset_quota_if_needed(db, row, commit=False)
    return row


def _live(now):
    return (DailyUsage.state == "pending") & (DailyUsage.lease_until > now)


def _entries(db, uid, day, now, *, lock=False):
    query = select(DailyUsage).where(DailyUsage.user_id == uid, or_(
        (DailyUsage.business_date == day) & (DailyUsage.state == "used"), _live(now)))
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return db.scalars(query).all()


def _held(entries, kind):
    return sum(r.source == "legacy" and r.state == "pending" and BUCKETS[r.bucket] == kind for r in entries)


def snapshot(db, uid, limits, now=None):
    now = now or datetime.utcnow()
    day = business_day(now)
    balances = {}
    for kind in ("chat", "liuyao_chat"):
        row = legacy(db, uid, kind, lock=True)
        balances[kind] = dict(quota_type=kind, total=row.total_quota if row else 0,
                              used=row.used_quota if row else 0, remaining=row.remaining if row else 0,
                              is_unlimited=bool(row and row.is_unlimited), period=row.period if row else "never")
    entries = _entries(db, uid, day, now)
    for kind, balance in balances.items():
        balance["reserved"] = _held(entries, kind)
    daily = {}
    for bucket, kind in BUCKETS.items():
        rows = [r for r in entries if r.source == "daily" and r.business_date == day and r.bucket == bucket]
        used = sum(r.state == "used" for r in rows)
        total = limits[bucket]
        remaining = max(0, total - len(rows))
        old = balances[kind]
        source = ("unlimited" if old["is_unlimited"] else "daily" if remaining else
                  "legacy_confirmation" if old["remaining"] > old["reserved"] else "exhausted")
        daily[bucket] = dict(quota_type=bucket, total=total, used=used, reserved=len(rows)-used,
                             remaining=remaining, is_unlimited=False, source=source)
    # Old clients have only one Liuyao counter. Use follow-up availability,
    # never add the non-interchangeable initial reading to it.
    result = dict(daily=daily, legacy=balances, resets_at=reset_at(day))
    for bucket in ("bazi_chat", "liuyao_followup"):
        kind = BUCKETS[bucket]
        q = balances[kind] if balances[kind]["is_unlimited"] else daily[bucket]
        result[kind] = {**q, "quota_type": kind}
    return result


def preflight(db, uid, kind):
    rules = policy(db)
    if rules and rules[0].get("user_ids") is not None and uid not in rules[0]["user_ids"]:
        db.info["shadow_version"] = rules[1]
        rules = None
    else:
        db.info.pop("shadow_version", None)
    if rules:
        # Serialize both initial openings and independent conversations on the
        # same account. Recheck exact availability after replay detection.
        if db.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Acquire a write lock for local tests.
            db.execute(text("UPDATE users SET id=id WHERE id=:uid"), {"uid": uid})
        db.execute(select(User.id).where(User.id == uid).with_for_update()).scalar_one()
    else:
        allowed, message, _ = QuotaService.check_available(db, uid, kind, commit=False)
        return None, None if allowed else message
    return rules, None


def reserve(db, reservation, bucket, rules, error, lease_until, now):
    if not rules:
        if error:
            raise HTTPException(429, error)
        if db.info.get("shadow_version"):
            reservation["shadow"] = (bucket, business_day(now), lease_until, db.info["shadow_version"])
        return
    uid, key = reservation["user_id"], reservation["request_key"]
    limits, version = rules
    row = db.get(DailyUsage, (uid, key), with_for_update=True, populate_existing=True)
    if row and (row.state == "used" or row.bucket != bucket):
        raise HTTPException(409, "原请求已经完成或来源已变化，请刷新记录。")
    day = row.business_date if row else business_day(now)
    source = "portrait"
    if bucket == "portrait":
        # Only the server's shared, profile-bound opening can enter this path.
        # Count the first portrait separately from later chart recalculations.
        previous = db.scalars(select(DailyUsage).where(
            DailyUsage.user_id == uid, DailyUsage.bucket == bucket,
            or_(DailyUsage.state == "used", _live(now))).with_for_update()).all()
        if not previous:
            from app.models.personal_report_request import PersonalReportRequest
            prior = db.scalar(select(PersonalReportRequest.profile_id).where(
                PersonalReportRequest.user_id == uid, PersonalReportRequest.state == "succeeded").limit(1))
            source = "recalculation" if prior else "portrait"
        else:
            source = "recalculation"
        if any(r.source == "recalculation" and r.business_date == day for r in previous):
            raise HTTPException(429, {"code": "DAILY_LIMIT", "bucket": bucket, "resets_at": reset_at(day),
                "message": "修改资料后每天可免费重算一次个人画像，请明天北京时间 0 点后再试。"})
    else:
        kind = BUCKETS[bucket]
        old = legacy(db, uid, kind, lock=True)
        entries = _entries(db, uid, day, now, lock=True)
        taken = [r for r in entries if r.source == "daily" and r.business_date == day and r.bucket == bucket]
        if old and old.is_unlimited:
            source = "unlimited"
        elif len(taken) < limits[bucket]:
            source = "daily"
        elif any(r.state == "pending" for r in taken):
            raise HTTPException(429, {"code": "QUOTA_RESERVED", "bucket": bucket, "resets_at": reset_at(day),
                "message": "有回复正在生成，请稍后刷新记录。"})
        elif old and old.remaining > _held(entries, kind):
            if not db.info.get("use_legacy"):
                raise HTTPException(429, {"code": "LEGACY_CONFIRMATION", "remaining": old.remaining - _held(entries, kind),
                    "bucket": bucket, "resets_at": reset_at(day),
                    "message": f"今日免费{LABELS[bucket]}次数已用完。是否使用 1 次原有余额？"})
            source = "legacy"
        else:
            held = _held(entries, kind)
            raise HTTPException(429, {"code": "QUOTA_RESERVED" if held else "DAILY_LIMIT",
                "bucket": bucket, "resets_at": reset_at(day),
                "message": "有回复正在生成，请稍后刷新记录。" if held else
                           f"今天的免费{LABELS[bucket]}次数已用完，明天 0 点恢复（北京时间）。"})
    if not row:
        row = DailyUsage(user_id=uid, request_key=key, business_date=day, bucket=bucket)
        db.add(row)
    row.state = "pending"
    row.source = source
    row.token = reservation["token"]
    row.lease_until = lease_until
    row.policy_version = version
    reservation["daily"] = True
    db.flush()


def finish(db, uid, kind, reservation):
    if not reservation or not reservation.get("daily"):
        allowed, message, _ = QuotaService.consume_completed(db, uid, kind)
        if not allowed:
            raise HTTPException(429, message)
        if reservation and reservation.get("shadow"):
            bucket, day, lease, version = reservation["shadow"]
            key = reservation["request_key"]
            if not db.get(DailyUsage, (uid, key)):
                db.add(DailyUsage(user_id=uid, request_key=key, bucket=bucket, business_date=day,
                    source="shadow", state="used", token=reservation["token"], lease_until=lease,
                    policy_version=version))
        return
    db.execute(select(User.id).where(User.id == uid).with_for_update()).scalar_one()
    row = db.get(DailyUsage, (uid, reservation["request_key"]), with_for_update=True, populate_existing=True)
    if (not row or row.state != "pending" or row.token != reservation["token"]
            or row.lease_until <= datetime.utcnow() or BUCKETS.get(row.bucket, "chat") != kind):
        raise HTTPException(409, "次数预留已变化，请先恢复原回复。")
    if row.source in ("legacy", "unlimited"):
        old = legacy(db, uid, kind, lock=True)
        if not old or old.remaining == 0 or (row.source == "unlimited" and not old.is_unlimited):
            raise HTTPException(429, "原有权益已变化，未扣次，请刷新。")
        old.used_quota += 1
    row.state = "used"


def release(db, reservation):
    if not reservation.get("daily"):
        return
    row = db.get(DailyUsage, (reservation["user_id"], reservation["request_key"]),
                 with_for_update=True, populate_existing=True)
    if row and row.token == reservation["token"] and row.state == "pending":
        row.state = "failed"
