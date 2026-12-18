from app.core.celery import celery_app
from app.core.logging import logger
from app.database import SessionLocal
from app.services.drift_report_service import run_all_checks


@celery_app.task(name="run_drift_checks")
def run_drift_checks_task():
    """Compare every model's recent inputs with its reference. Runs on a schedule."""
    db = SessionLocal()
    try:
        summary = run_all_checks(db)
        logger.info("[Drift] scheduled check done: %s", summary)
        return summary
    finally:
        db.close()
