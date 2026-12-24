"""Stage model acceptance with synthetic charts. No customer data, orders or passes."""
import argparse
import json
from datetime import date, time
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.chat import deepseek_client, utils
from app.config import settings
from app.db import SessionLocal
from app.models import Conversation
from app.services import reading_reports, reading_sales, reading_trials, reading_prompts, reading_evidence
from app.services.profile_service import ProfileService


def sample(gender, birth):
    raw = ProfileService._calculate_bazi_chart(gender, "solar", birth, time(14, 20), "上海", 121.47, 31.23)
    chart = reading_reports.chart_for(Conversation(bazi_chart_snapshot=raw))
    if not chart or not chart.get("dayun"):
        raise ValueError("测试排盘不完整")
    return chart


def check(code, config, sections, charts):
    prompt = config["content"]
    if code in reading_sales.REPORTS:
        data = charts if code == reading_sales.PAIR else {"甲": charts["甲"]}
        body = reading_reports.compose(code, config, data, sections)
        return body, reading_reports.complete_report(body, sections)
    question = "我想从运营转产品，新岗位职责不明确。留在原团队还是接受新机会？该核实什么？"
    modern = config.get("edition") == 2
    extra = []
    if modern:
        facts = reading_evidence.chart_facts(charts["甲"])
        query = config["keywords"] + " " + reading_evidence.query_hint(facts) + " " + question
        hits = reading_evidence.passages(query, limit=3)
        extra.append({"role": "user", "content": json.dumps({
            "命盘依据": facts, "知识摘录": hits}, ensure_ascii=False)})
        prompt = config["guidance"] + "\n" + prompt
    base = utils.build_full_system_prompt(utils.load_system_prompt_from_db(),
        [] if modern else reading_evidence.passages(question), paipan=charts["甲"])
    messages = [{"role": "system", "content": base}, {"role": "system", "content": prompt},
                *extra, {"role": "user", "content": question}]
    answer = "".join(deepseek_client.call_deepseek_stream(messages, require_complete=True, log_prompt=False)).strip()
    if modern:
        return answer, reading_prompts.valid_answer(answer, code=code, followup=False, sources=len(hits))
    if code == reading_sales.QUICK:
        return answer, 40 <= len(answer) <= 600
    return answer, all("### " + label in answer for label in ("核心观察", "分析依据", "现实建议"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="调用真实模型，产生模型费用")
    args = parser.parse_args()
    if not reading_trials.stage_enabled():
        parser.error("仅限开启管理员体验的 Stage 和 fate_stage 库")
    if args.live and not settings.deepseek_api_key:
        parser.error("未配置模型密钥")
    charts = {"甲": sample("female", date(1990, 5, 18)), "乙": sample("male", date(1992, 8, 21))}
    cases = {}
    with SessionLocal() as db:
        for code in reading_sales.SELLABLE_CODES:
            product = reading_sales.listed_product(db, code)
            print(code, "配置正常" if product else "缺少商品、有效权益或提示词")
            if product:
                version, config = reading_prompts.current(db, code)
                print("版本", version, "新版" if config.get("edition") == 2 else "旧版")
                if config.get("edition") == 2:
                    for kind in (("bazi", "liuyao") if code in reading_sales.QUESTIONS else ("bazi",)):
                        hits = reading_evidence.passages(config["keywords"], kind)
                        print(kind, "检索命中", len(hits))
                        if not hits:
                            print("请检查索引和关键词，未执行模型验收")
                            return 1
                cases[code] = (config, product.features.get("sections"))
    if len(cases) != len(reading_sales.SELLABLE_CODES):
        return 1
    if not args.live:
        print("仅完成排盘和配置检查，未调用模型。")
        return 0
    output = Path(tempfile.mkdtemp(prefix="stage-readings-"))
    print("验收文件目录", output, flush=True)
    failed = False
    for code, (prompt, sections) in cases.items():
        try:
            body, ok = check(code, prompt, sections, charts)
            (output / (code + ".md")).write_text(body, encoding="utf-8")
            print(code, len(body), "结构通过" if ok else "结构异常", flush=True)
            failed |= not ok
        except Exception as exc:
            failed = True
            print(code, "调用失败", type(exc).__name__, flush=True)
    print("请人工复核各份内容的依据、差异和建议是否符合商品描述。")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
