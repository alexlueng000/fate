"""Deterministic, bounded inputs for the seven paid services."""
from datetime import datetime
from functools import lru_cache
import re
from zoneinfo import ZoneInfo

from lunar_python import Solar

from app.bazi_engine.interpretation import facts_for
from app.bazi_engine.relations import LocatedSymbol, find_stem_relations, find_branch_relations
from app.core.logging import get_logger

logger = get_logger("paid_reading")


def passages(query, kind="bazi", limit=4):
    try:
        from app.chat.rag import retrieve_kb
        found = retrieve_kb(query[:800], kb_type=kind, k=limit*3)
    except Exception as exc:
        logger.warning("reading_retrieval_unavailable", kb_type=kind, error=type(exc).__name__)
        return []
    # Re-rank passages within overlapping index windows. Keep the subject near
    # the match instead of cutting every chunk at the same character offset.
    terms = set(re.findall(r"[一-鿿]{2,8}", query[:300]))
    candidates = {}
    for raw in found:
        body = re.sub(r"^【[^】]*】", "", raw).strip()
        rows = [row.strip() for row in body.splitlines() if row.strip()]
        for index, row in enumerate(rows):
            if len(row) < 18 and len(rows) > 1:
                row = " ".join(rows[index:index+3])
            if not row or re.search(r"必死|有灾|克妻|克夫|克父|短命|必离|必败|必有大祸|不利婚姻", row):
                continue
            score = sum(1 for term in terms if term in row)
            if not score and len(rows) > 1:
                continue
            candidates[row[:650]] = score
    ranked = sorted(candidates, key=candidates.get, reverse=True)
    result = []
    for row in ranked:
        if any(row in previous or previous in row for previous in result):
            continue
        result.append(row)
        if len(result) == limit:
            break
    return [f"[资料{i}] {row}" for i, row in enumerate(result, 1)]


def chart_facts(chart):
    # Recompute from the four pillars even for reports purchased before enrichment.
    _, facts = facts_for({"four_pillars": chart["four_pillars"]})
    facts["大运"] = [{k: row[k] for k in ("age", "start_year", "pillar") if k in row}
                   for row in (chart.get("dayun") or [])[:12] if isinstance(row, dict)]
    facts["四柱干支"] = ["".join(p) for p in facts["four_pillars"].values()]
    return facts


def query_hint(facts):
    return f"{facts['day_master']}日主 {facts['month_branch']}月 " + " ".join(
        row["ten_god"] for row in facts["pillar_details"].values())


@lru_cache(maxsize=8)
def calendar(year):
    # Compare the day before/after each Jie, avoiding ambiguity during the transition.
    terms = Solar.fromYmd(year, 7, 1).getLunar().getJieQiTable()
    result = {}
    for term in "小寒 立春 惊蛰 清明 立夏 芒种 小暑 立秋 白露 寒露 立冬 大雪".split():
        point = terms[term]
        before, after = (point.next(n).getLunar() for n in (-1, 1))
        result[f"{point.getMonth()}月"] = {
            "交节": term + point.toYmdHms(),
            "前后月柱": [before.getMonthInGanZhiExact(), after.getMonthInGanZhiExact()],
            "前后年柱": [before.getYearInGanZhiExact(), after.getYearInGanZhiExact()]}
    return result


def report_context(code, data, focus):
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    charts = {label: chart_facts(chart) for label, chart in data.items()}
    context = {"命盘": charts, "北京时间": now.date().isoformat(), "用户希望重点讨论": focus,
               "逐年立春后年柱": {str(y): calendar(y)["3月"]["前后年柱"][0]
                              for y in range(now.year, now.year+3)}}
    if code == "REPORT_YEAR_2027":
        context["2027节气换月（北京时间）"] = calendar(2027)
    if "乙" in charts:
        # Engine positions are local slot names only; expose explicit person labels.
        relations = []
        for i, analyze in enumerate((find_stem_relations, find_branch_relations)):
            symbols = [LocatedSymbol(position=slot, symbol=charts[label]["four_pillars"]["day"][i])
                       for label, slot in (("甲", "day"), ("乙", "hour"))]
            relations.extend(r.relation.value for r in analyze(symbols))
        context["甲乙日柱之间的干支关系"] = relations
    return context
