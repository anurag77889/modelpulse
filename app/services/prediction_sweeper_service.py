from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.logging import logger
from app.models.prediction import Prediction

# A prediction still unprocessed after this long has most likely lost its job.
STALE_AFTER = timedelta(minutes=5)

# Re-queue a prediction at most this many times, then stop and shout. A
# prediction that fails five times has a problem a retry will not fix.
MAX_ATTEMPTS = 5

# Work through the backlog in slices so one sweep stays short.
BATCH_SIZE = 500


def requeue_unprocessed_predictions(db: Session, enqueue) -> dict:
    """
    Re-queue predictions whose background job was lost.

    `enqueue(prediction_id)` queues one job. The attempt counter only goes up
    after a job was queued, so a broker outage does not use up a prediction's
    attempts: the sweep stops at the first failure and tries again next time.
    """
    cutoff = datetime.now(UTC) - STALE_AFTER

    stale = (
        db.query(Prediction.id, Prediction.processing_attempts)
        .filter(Prediction.processed_at.is_(None), Prediction.created_at < cutoff)
        .order_by(Prediction.created_at)
        .limit(BATCH_SIZE)
        .all()
    )

    requeued = 0
    gave_up = 0
    for prediction_id, attempts in stale:
        if attempts >= MAX_ATTEMPTS:
            gave_up += 1
            logger.error(
                "Prediction %s is still unprocessed after %d attempts; "
                "giving up. Needs a look.",
                prediction_id,
                attempts,
            )
            continue

        try:
            enqueue(prediction_id)
        except Exception:
            logger.exception("Broker unavailable; sweep stopped early")
            break

        db.execute(
            update(Prediction)
            .where(Prediction.id == prediction_id)
            .values(processing_attempts=Prediction.processing_attempts + 1)
        )
        db.commit()
        requeued += 1

    if requeued or gave_up:
        logger.warning(
            "Sweeper: re-queued %d unprocessed prediction(s), gave up on %d",
            requeued,
            gave_up,
        )
    return {"requeued": requeued, "gave_up": gave_up}
