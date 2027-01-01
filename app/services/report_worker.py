"""Consume committed report jobs independently of browser and gateway connections."""
from datetime import datetime
from threading import Event, Thread

from sqlalchemy import select, update

from app.core.logging import get_logger
from app.db import SessionLocal
from app.models import Order
from app.models.consultation import ReadingReport
from app.services import reading_reports as reports, reading_trials

logger = get_logger("report_worker")


def run_one(sessions=SessionLocal):
    statuses = ["PAID"]
    if reading_trials.stage_enabled():
        statuses.append("PREVIEW")
    with sessions() as db:
        row = db.execute(select(Order.user_id, Order.id, Order.status)
                         .join(ReadingReport, ReadingReport.order_id == Order.id)
                         .where(ReadingReport.token == reports.QUEUED, Order.status.in_(statuses))
                         .order_by(Order.id).limit(1)).first()
        if not row:
            return False
        uid, oid, status = row
        trial = status == "PREVIEW"
        try:
            # Recheck under a row lock: a refund or another worker can win the race.
            report, product = reports.find(db, uid, oid, lock=True, trial=trial)
            if report.token != reports.QUEUED:
                return True
            args = reports.claim(db, uid, report, product, None, trial)
        except Exception as exc:
            db.rollback()
            db.execute(update(ReadingReport).where(
                ReadingReport.order_id == oid, ReadingReport.token == reports.QUEUED
            ).values(token=None, started_at=datetime.utcnow()))
            db.commit()
            logger.warning("report_claim_failed", order_id=oid, error=type(exc).__name__)
            return True
    # No DB connection held during model inference.
    reports.generate(*args)
    return True


class ReportWorker(Thread):
    def __init__(self):
        super().__init__(name="report-worker", daemon=True)
        self.stop = Event()

    def run(self):
        while not self.stop.is_set():
            try:
                if run_one():
                    continue
            except Exception as exc:
                logger.warning("report_worker_error", error=type(exc).__name__)
            self.stop.wait(3)
