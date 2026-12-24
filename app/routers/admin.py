# app/routers/admin.py
from __future__ import annotations

import json
from typing import Optional, Literal, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, ValidationError, validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db import get_db
from app.services import reading_prompts, reading_sales, reading_evidence
from ..deps import get_admin_user
from ..chat.utils import clear_prompt_cache

# 可选：若你项目里已有 get_redis，这里自动引用；没有也可运行（失效缓存会跳过）
try:
    from ..core.redis_dep import get_redis  # 你的项目里若有这个依赖
except Exception:
    async def get_redis():
        return None  # 占位，保证本文件可用

# -----------------------------
# 配置
# -----------------------------
ALLOWED_KEYS = {
    "system_prompt",
    "quick_buttons",
    "report_system_prompt",
    "liuyao_system_prompt",
    "liuyao_quick_buttons",
    "bazi_intro",
    "daily_quota",
}
CACHE_PREFIX = "cfg:"  # Redis 前缀，例如 cfg:system_prompt:v1
CACHE_VER = "v1"

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(get_admin_user)]
)

# ========== Pydantic Schemas ==========

class ConfigSaveReq(BaseModel):
    key: Literal[
        "system_prompt",
        "quick_buttons",
        "report_system_prompt",
        "liuyao_system_prompt",
        "liuyao_quick_buttons",
        "bazi_intro",
        "daily_quota",
    ]
    value_json: dict = Field(..., description="完整配置 JSON")
    comment: Optional[str] = Field(None, max_length=255)

    @validator("value_json")
    def validate_shape(cls, v, values):
        key = values.get("key")
        if key == "daily_quota":
            from app.services.daily_quota import validate_limits
            return validate_limits(v)
        # 轻量 JSON 结构校验，可按需加严
        if key in ("system_prompt", "report_system_prompt", "liuyao_system_prompt", "bazi_intro"):
            if not isinstance(v.get("content"), str) or not v["content"].strip():
                raise ValueError(f"{key}.value_json.content 必须为非空字符串")
        elif key in ("quick_buttons", "liuyao_quick_buttons"):
            items = v.get("items", [])
            if not isinstance(items, list):
                raise ValueError(f"{key}.value_json.items 必须为数组")
            for i, it in enumerate(items):
                if not isinstance(it.get("label"), str) or not it["label"].strip():
                    raise ValueError(f"items[{i}].label 必须为非空字符串")
                if not isinstance(it.get("prompt"), str) or not it["prompt"].strip():
                    raise ValueError(f"items[{i}].prompt 必须为非空字符串")
                if not isinstance(it.get("order"), int):
                    raise ValueError(f"items[{i}].order 必须为整数")
                if not isinstance(it.get("active"), bool):
                    raise ValueError(f"items[{i}].active 必须为布尔值")
        return v


class ConfigRollbackReq(BaseModel):
    key: Literal[
        "system_prompt",
        "quick_buttons",
        "report_system_prompt",
        "liuyao_system_prompt",
        "liuyao_quick_buttons",
        "bazi_intro",
        "daily_quota",
    ]
    version: int = Field(..., ge=1, description="目标历史版本号")
    comment: Optional[str] = Field(None, max_length=255)

# ========== 工具函数 ==========

async def invalidate_cache(r, key: str):
    if not r:
        clear_prompt_cache(key)
        return
    try:
        await r.delete(f"{CACHE_PREFIX}{key}:{CACHE_VER}")
    except Exception:
        pass
    clear_prompt_cache(key)

def fetch_current(db: Session, key: str) -> Optional[dict]:
    row = db.execute(
        text("SELECT cfg_key, value_json, version, updated_at, editor_id, comment "
             "FROM app_config WHERE cfg_key=:k AND is_active=1"),
        {"k": key}
    ).mappings().first()
    if not row:
        return None
    # 确保 value_json 是字典类型（MySQL JSON 类型有时返回字符串）
    value_json = row["value_json"]
    if isinstance(value_json, str):
        value_json = json.loads(value_json)
    return {
        "key": row["cfg_key"],
        "value_json": value_json,
        "version": row["version"],
        "updated_at": row["updated_at"],
        "editor_id": row["editor_id"],
        "comment": row["comment"],
    }

def fetch_revision(db: Session, key: str, version: int) -> Optional[dict]:
    row = db.execute(
        text("SELECT cfg_key, value_json, version, created_at, editor_id, comment "
             "FROM app_config_revisions WHERE cfg_key=:k AND version=:v"),
        {"k": key, "v": version}
    ).mappings().first()
    if not row:
        return None
    # 确保 value_json 是字典类型
    result = dict(row)
    if isinstance(result.get("value_json"), str):
        result["value_json"] = json.loads(result["value_json"])
    return result

def next_version(db: Session, key: str) -> int:
    row = db.execute(
        text("SELECT COALESCE(MAX(version), 0) AS v FROM app_config_revisions WHERE cfg_key=:k"),
        {"k": key}
    ).mappings().first()
    return int(row["v"] or 0) + 1

def upsert_current(db: Session, key: str, value_json: dict, version: int, editor_id: Optional[int], comment: Optional[str]):
    # app_config 主表：仅保存当前版本
    payload = json.dumps(value_json, ensure_ascii=False)
    db.execute(text(
        "INSERT INTO app_config (cfg_key, value_json, version, is_active, editor_id, comment) "
        "VALUES (:k, CAST(:v AS JSON), :ver, 1, :eid, :cmt) "
        "ON DUPLICATE KEY UPDATE value_json=VALUES(value_json), version=VALUES(version), "
        "is_active=1, editor_id=VALUES(editor_id), comment=VALUES(comment), updated_at=NOW()"
    ), {"k": key, "v": payload, "ver": version, "eid": editor_id, "cmt": comment})

def insert_revision(db: Session, key: str, value_json: dict, version: int, editor_id: Optional[int], comment: Optional[str]):
    payload = json.dumps(value_json, ensure_ascii=False)
    db.execute(text(
        "INSERT INTO app_config_revisions (cfg_key, value_json, version, editor_id, comment) "
        "VALUES (:k, CAST(:v AS JSON), :ver, :eid, :cmt)"
    ), {"k": key, "v": payload, "ver": version, "eid": editor_id, "cmt": comment})

# ========== 管理端接口（改查） ==========

@router.get("/config")
def admin_get_config(
    key: str = Query(..., description="配置项 key"),
    db: Session = Depends(get_db)
):
    if key not in ALLOWED_KEYS:
        raise HTTPException(400, f"不支持的 key：{key}")
    data = fetch_current(db, key)
    if not data:
        raise HTTPException(404, f"未找到配置：{key}")
    return data

@router.get("/config/revisions")
def admin_get_revisions(
    key: str = Query(...),
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db)
):
    if key not in ALLOWED_KEYS:
        raise HTTPException(400, f"不支持的 key：{key}")
    rows = db.execute(text(
        "SELECT cfg_key, version, created_at, editor_id, comment "
        "FROM app_config_revisions WHERE cfg_key=:k "
        "ORDER BY version DESC LIMIT :lim OFFSET :off"
    ), {"k": key, "lim": limit, "off": offset}).mappings().all()
    return [dict(r) for r in rows]


@router.get("/config/revision")
def admin_get_revision(
    key: str = Query(..., description="配置项 key"),
    version: int = Query(..., ge=1, description="版本号"),
    db: Session = Depends(get_db)
):
    """获取指定历史版本的完整详情，包括 value_json 内容"""
    if key not in ALLOWED_KEYS:
        raise HTTPException(400, f"不支持的 key：{key}")
    row = db.execute(text(
        "SELECT cfg_key, value_json, version, created_at, editor_id, comment "
        "FROM app_config_revisions WHERE cfg_key=:k AND version=:v"
    ), {"k": key, "v": version}).mappings().first()
    if not row:
        raise HTTPException(404, f"找不到版本：{key} v{version}")
    # 确保 value_json 是字典类型
    value_json = row["value_json"]
    if isinstance(value_json, str):
        value_json = json.loads(value_json)
    return {
        "key": row["cfg_key"],
        "value_json": value_json,
        "version": row["version"],
        "created_at": row["created_at"],
        "editor_id": row["editor_id"],
        "comment": row["comment"],
    }

@router.post("/config/save")
async def admin_save_config(
    payload: ConfigSaveReq,
    db: Session = Depends(get_db),
    r = Depends(get_redis)
):
    key = payload.key
    if key not in ALLOWED_KEYS:
        raise HTTPException(400, f"不支持的 key：{key}")

    if key == "daily_quota" and not fetch_current(db, key):
        raise HTTPException(409, "请先执行每日额度迁移。")
    # 版本号：在历史上 +1
    ver = next_version(db, key)

    # 这里 editor_id 先留空，等你接入 /me 后可以填当前管理员ID
    editor_id = None

    # 写修订历史 + 覆盖当前版本（事务）
    insert_revision(db, key, payload.value_json, ver, editor_id, payload.comment)
    upsert_current(db, key, payload.value_json, ver, editor_id, payload.comment)
    db.commit()

    await invalidate_cache(r, key)
    return {"ok": True, "key": key, "version": ver}

@router.post("/config/rollback")
async def admin_rollback_config(
    payload: ConfigRollbackReq,
    db: Session = Depends(get_db),
    r = Depends(get_redis)
):
    key = payload.key
    if key not in ALLOWED_KEYS:
        raise HTTPException(400, f"不支持的 key：{key}")

    rev = fetch_revision(db, key, payload.version)
    if not rev:
        raise HTTPException(404, f"找不到版本：{key} v{payload.version}")

    # 用历史版本的 value 作为新版本保存（version 继续自增）
    new_version = next_version(db, key)
    editor_id = None
    value_json = rev["value_json"]

    insert_revision(db, key, value_json, new_version, editor_id, payload.comment or f"rollback from v{payload.version}")
    upsert_current(db, key, value_json, new_version, editor_id, payload.comment or f"rollback from v{payload.version}")
    db.commit()

    await invalidate_cache(r, key)
    return {"ok": True, "key": key, "version": new_version}


# Separate from general config: fixed product allowlist, editor attribution, optimistic writes.


class ReadingPromptUpdate(BaseModel):
    expected_version: int = Field(ge=1)
    content: str = Field(max_length=12000)
    guidance: str = Field(max_length=4000)
    keywords: str = Field(max_length=200)
    followup: str = Field(default="", max_length=4000)
    comment: str = Field(default="", max_length=255)


def reading_key(code):
    if code not in reading_sales.CODES:
        raise HTTPException(404, "未知服务")
    return reading_sales.prompt_key(code)


@router.get("/reading-prompts/{code}")
def reading_prompt(code: str, db: Session = Depends(get_db)):
    key = reading_key(code)
    version, current = reading_prompts.current(db, code)
    if not version:
        raise HTTPException(404, "请先初始化该商品的提示词并确认已启用")
    rows = db.execute(text("SELECT version,created_at,editor_id,comment FROM app_config_revisions "
                           "WHERE cfg_key=:key ORDER BY version DESC LIMIT 30"), {"key": key}).mappings()
    revisions = [dict(r) for r in rows]
    from app.models import Product
    product = db.query(Product).filter_by(code=code).first()
    return dict(version=version, current=current, recommended=reading_prompts.defaults()[code],
                sections=(product.features or {}).get("sections", []) if product else [],
                limits=reading_prompts.LIMITS.get(code), revisions=revisions)


@router.post("/reading-prompts/{code}")
def edit_reading_prompt(code: str, body: ReadingPromptUpdate, db: Session = Depends(get_db),
                        admin=Depends(get_admin_user)):
    reading_key(code)
    config = {k: v.strip() for k, v in body.model_dump().items() if k in ("content", "guidance", "keywords", "followup")}
    if code not in reading_sales.QUESTIONS:
        config.pop("followup")
    version = reading_prompts.publish(db, code, body.expected_version, {**config, "edition": 2},
                                      admin.id, body.comment.strip() or "更新付费解读提示词")
    db.commit()
    return {"version": version}


@router.post("/reading-prompts/{code}/restore/{version}")
def restore_reading_prompt(code: str, version: int, expected_version: int = Query(ge=1),
                           db: Session = Depends(get_db), admin=Depends(get_admin_user)):
    revision = fetch_revision(db, reading_key(code), version)
    if not revision:
        raise HTTPException(404, "找不到该历史版本")
    new = reading_prompts.publish(db, code, expected_version, revision["value_json"],
                                  admin.id, f"恢复 v{version}")
    db.commit()
    return {"version": new}


@router.get("/reading-prompts/{code}/preview")
def preview_retrieval(code: str, keywords: str = Query(min_length=1, max_length=200),
                      kind: Literal["bazi", "liuyao"] = "bazi"):
    reading_key(code)
    if code in reading_sales.REPORTS and kind != "bazi":
        raise HTTPException(422, "此报告仅使用八字知识库")
    return {"passages": reading_evidence.passages(keywords, kind)}
