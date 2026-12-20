"""Versioned paid-service templates. Only app_config is read during generation."""
import json
import re
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import text

from app.services import reading_sales as sales

ROOT = Path(__file__).resolve().parents[2] / "scripts"
# Target range, minimum section length, maximum chapters per request.
LIMITS = {
    "REPORT_CAREER_V1": (2000, 3000, 450, 3),
    "REPORT_LOVE_V1": (2000, 3000, 450, 3),
    sales.PAIR: (3000, 4000, 650, 3),
    "REPORT_YEAR_2027": (4000, 6000, 180, 5),
    "REPORT_BOOK_V1": (6000, 10000, 550, 3),
}


def defaults():
    seed = json.loads((ROOT / "reading_prompts.json").read_text(encoding="utf-8"))
    result = seed["products"]
    for code in sales.CODES:
        item = result[code]
        item["edition"] = 2
        item["guidance"] = seed["guidance"]
    return result


def decode(value):
    return json.loads(value) if isinstance(value, str) else value


def current(db, code, *, lock=False):
    suffix = " FOR UPDATE" if lock and db.get_bind().dialect.name == "mysql" else ""
    row = db.execute(text("SELECT version, value_json FROM app_config WHERE cfg_key=:key "
                          "AND is_active=1 ORDER BY version DESC LIMIT 1" + suffix),
                     {"key": sales.prompt_key(code)}).first()
    return (row.version, decode(row.value_json)) if row else (0, {})


def publish(db, code, expected, config, editor, comment):
    if code not in sales.CODES:
        raise HTTPException(404, "未知服务")
    version, old = current(db, code, lock=True)
    if not version or version != expected:
        raise HTTPException(409, "当前版本已变更或商品尚未初始化，请重新加载")
    fields = {"content": 12000}
    if config.get("edition") == 2:
        fields.update(guidance=4000, keywords=200)
        if code in sales.QUESTIONS:
            fields["followup"] = 4000
    for name, limit in fields.items():
        value = config.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise HTTPException(422, f"{name} 不能为空且不能超过 {limit} 字")
    if code == sales.CODE and config.get("edition") == 2:
        headings = re.findall(r"^###[ \t]+([^\n]+)$", config["content"], re.M)
        if [s.strip() for s in headings] != ["核心观察", "分析依据", "现实建议"]:
            raise HTTPException(422, "深度解读请保留核心观察、分析依据、现实建议三个独立三级标题")
    key = sales.prompt_key(code)
    last = db.scalar(text("SELECT MAX(version) FROM app_config_revisions WHERE cfg_key=:key"), {"key": key})
    new = max(last or 0, version) + 1
    insert = text("INSERT INTO app_config_revisions (cfg_key,version,value_json,editor_id,comment) "
                  "VALUES (:key,:version,:value,:editor,:comment)")
    if not db.scalar(text("SELECT 1 FROM app_config_revisions WHERE cfg_key=:key AND version=:v"),
                     {"key": key, "v": version}):
        db.execute(insert, dict(key=key, version=version, value=json.dumps(old, ensure_ascii=False),
                                editor=None, comment="首次编辑前备份"))
    params = dict(key=key, version=new, value=json.dumps(config, ensure_ascii=False), editor=editor, comment=comment)
    changed = db.execute(text("UPDATE app_config SET value_json=:value,version=:version,editor_id=:editor,"
                              "comment=:comment,updated_at=CURRENT_TIMESTAMP "
                              "WHERE cfg_key=:key AND version=:expected AND is_active=1"),
                         {**params, "expected": version})
    if changed.rowcount != 1:
        raise HTTPException(409, "配置冲突，请重新加载")
    db.execute(insert, params)
    return new


def upgrade(db, apply=False):
    # Never silently replace an operator's custom text, even on first installation.
    old = {}
    for suffix in ("offer", "tiers"):
        sql = (ROOT / f"2026-12-19_reading_{suffix}.sql").read_text(encoding="utf-8")
        old.update(re.findall(r"SELECT '([\w]+_prompt)',\s*1,\s*1,\s*JSON_OBJECT\('content',\s*'([^']+)'\)", sql))
    result = {}
    for code, item in defaults().items():
        version, value = current(db, code)
        if not version:
            result[code] = "缺少启用的初始配置"
        elif value.get("edition") == 2:
            result[code] = "已启用新版"
        elif version != 1 or value != {"content": old[sales.prompt_key(code)]}:
            result[code] = "保留人工修改，请在后台核对"
        elif apply:
            result[code] = f"已发布 v{publish(db, code, version, item, None, '升级付费解读模板')}"
        else:
            result[code] = "可升级"
    return result


def valid_answer(answer, *, code, followup, sources):
    compact = re.sub(r"\s+", "", answer)
    minimum = 40 if followup else (80 if code == sales.QUICK else 300)
    if len(compact) < minimum or len({compact[i:i+10] for i in range(len(compact)-9)}) < len(compact)*0.4:
        return False
    if any(int(n) not in range(1, sources+1) for n in re.findall(r"\[资料(\d+)\]", answer)):
        return False
    if not followup and code == sales.CODE:
        chunks = re.split(r"^###[ \t]+([^\n]+)$", answer, flags=re.MULTILINE)
        return ([s.strip() for s in chunks[1::2]] == ["核心观察", "分析依据", "现实建议"]
                and all(len(part.strip()) >= 30 for part in chunks[2::2]))
    return True
