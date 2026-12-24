"""Read-only service and model totals. Run with python -m scripts.reading_metrics."""
import argparse
import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import case, func, select

from app.db import SessionLocal
from app.models import Order, Product
from app.models.api_call_log import ApiCallLog as Log
from app.models.chat_turn_request import ChatTurnRequest as Chat
from app.models.consultation import ConsultationPass as Pass, ConsultationRequest as Turn, ReadingReport as Report


def count_if(condition):
    return func.sum(case((condition, 1), else_=0))


def ratio(numerator, denominator):
    return round(float(numerator) / float(denominator), 4) if denominator else None


def cost(rate, hit, miss, output):
    if rate is None:
        return None
    prices = [Decimal(str(rate[key])) for key in ("hit", "miss", "output")]
    if not all(p.is_finite() and p >= 0 for p in prices):
        raise ValueError("Rates must be non-negative finite numbers")
    return str(sum(p * n for p, n in zip(prices, (hit, miss, output))) / 1_000_000)


def collect(db, since, rates):
    usage, saved = [], []
    unknown = (Log.prompt_tokens + Log.completion_tokens == 0) | (
        Log.prompt_tokens != Log.prompt_cache_hit_tokens + Log.prompt_cache_miss_tokens)
    models = select(Log.caller, Log.model, func.count(), count_if(Log.attempt > 0), count_if(unknown),
                    func.sum(Log.prompt_cache_hit_tokens), func.sum(Log.prompt_cache_miss_tokens),
                    func.sum(Log.completion_tokens), count_if(Log.success)).where(
                        Log.created_at >= since).group_by(Log.caller, Log.model)
    for caller, model, total, retries, missing, hit, miss, output, ok in db.execute(models):
        usage.append(dict(service=caller, model=model, calls=int(total), successful=int(ok),
                          retry_fraction=ratio(retries, total), missing_usage=int(missing),
                          cache_hit=int(hit), cache_miss=int(miss), output=int(output),
                          estimated_cny=None if missing else cost(rates.get(model), hit, miss, output)))
    ordinary = select(Chat.kind, func.count(), count_if(Chat.state == "succeeded")).where(
        Chat.updated_at >= since).group_by(Chat.kind)
    paid = select(Product.code, func.count(), count_if(Turn.status == "SUCCEEDED")).select_from(Turn).join(
        Pass, Pass.id == Turn.pass_id).join(Order, Order.id == Pass.order_id).join(
        Product, Product.id == Order.product_id).where(Turn.created_at >= since, Order.status == "PAID").group_by(Product.code)
    for query in (ordinary, paid):
        for service, total, ok in db.execute(query):
            saved.append(dict(service=service, requests=int(total), saved=int(ok), save_fraction=ratio(ok, total)))
    reports = select(Product.code, func.count(), count_if(Report.body.is_not(None)), count_if(Report.attempts > 1)
                     ).select_from(Report).join(Order, Order.id == Report.order_id).join(
                         Product, Product.id == Order.product_id).where(
                             Report.started_at >= since, Order.status == "PAID").group_by(Product.code)
    for service, total, ok, retried in db.execute(reports):
        saved.append(dict(service=service, reports=int(total), saved=int(ok), save_fraction=ratio(ok, total),
                          retried_fraction=ratio(retried, total)))
    return dict(since_utc=since.isoformat(), calls=usage, delivery=saved)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--rates", type=Path, help="JSON per model with hit, miss and output CNY per million tokens")
    args = parser.parse_args()
    with SessionLocal() as session:
        print(json.dumps(collect(session, datetime.utcnow() - timedelta(days=args.days),
                                 json.loads(args.rates.read_text()) if args.rates else {}), ensure_ascii=False, indent=2))
