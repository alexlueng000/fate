"""Stage model acceptance with synthetic charts. No customer data, orders or passes."""
import argparse
from datetime import date, time
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.chat import deepseek_client, utils
from app.config import settings
from app.db import SessionLocal
from app.models import Conversation
from app.services import reading_reports, reading_sales, reading_trials
from app.services.profile_service import ProfileService


def sample(gender, birth):
    raw = ProfileService._calculate_bazi_chart(gender, "solar", birth, time(14, 20), "上海", 121.47, 31.23)
    chart = reading_reports.chart_for(Conversation(bazi_chart_snapshot=raw))
    if not chart or not chart.get("dayun"):
        raise ValueError("测试排盘不完整")
    return chart


def check(code, prompt, sections, charts):
    if code in reading_sales.REPORTS:
        data = charts if code == reading_sales.PAIR else {"甲": charts["甲"]}
        body = reading_reports.request_report(prompt, data)
        return body, reading_reports.complete_report(body, sections)
    question = "我想从运营转产品，新岗位职责不明确。留在原团队还是接受新机会？该核实什么？"
    from app.chat.rag import retrieve_kb
    try:
        passages = retrieve_kb(question, kb_type="bazi")
    except Exception:
        passages = []
    base = utils.build_full_system_prompt(utils.load_system_prompt_from_db(), passages, paipan=charts["甲"])
    messages = [{"role": "system", "content": base}, {"role": "system", "content": prompt},
                {"role": "user", "content": question}]
    answer = "".join(deepseek_client.call_deepseek_stream(messages, require_complete=True)).strip()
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
        for code in reading_sales.CODES:
            product = reading_sales.listed_product(db, code)
            print(code, "配置正常" if product else "缺少商品、有效权益或提示词")
            if product:
                cases[code] = (reading_sales.first_prompt(db, code), product.features.get("sections"))
    if len(cases) != len(reading_sales.CODES):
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
