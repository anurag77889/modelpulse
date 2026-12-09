from sqlalchemy.exc import InterfaceError, OperationalError

from app.core.celery import celery_app
from app.core.logging import logger
from app.database import SessionLocal
from app.services.prediction_processing_service import process_prediction
from app.services.prediction_sweeper_service import requeue_unprocessed_predictions

# Only trouble that can go away by itself is worth retrying: the database
# dropping a connection or restarting. A bug raises the same error every time,
# so retrying it only delays the failure; those fail at once and the sweeper
# (a few attempts, then an error log) takes over.
TRANSIENT_ERRORS = (OperationalError, InterfaceError)


@celery_app.task(
    name="process_prediction",
    bind=True,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=3,
)
def process_prediction_task(self, prediction_id: int):
    db = SessionLocal()

    try:
        logger.info(
            "Processing prediction %s (attempt %d/%d)",
            prediction_id,
            self.request.retries + 1,
            self.max_retries + 1,
        )

        process_prediction(db, prediction_id)

        logger.info(
            "Successfully processed prediction %s",
            prediction_id,
        )

    except Exception:
        logger.exception(
            "Processing prediction %s failed (attempt %d/%d)",
            prediction_id,
            self.request.retries + 1,
            self.max_retries + 1,
        )
        raise

    finally:
        db.close()


@celery_app.task(name="sweep_unprocessed_predictions")
def sweep_unprocessed_predictions_task():
    """Re-queue predictions whose processing job was lost. Runs on a schedule."""
    db = SessionLocal()
    try:
        return requeue_unprocessed_predictions(db, process_prediction_task.delay)
    finally:
        db.close()
