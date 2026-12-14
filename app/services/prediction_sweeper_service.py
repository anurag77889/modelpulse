from datetime import UTC, datetime, timedelta

from sqlalchemy import func, update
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

# How many stuck prediction ids to name in the log line.
STUCK_SAMPLE = 10


def requeue_unprocessed_predictions(db: Session, enqueue) -> dict:
    """
    Re-queue predictions whose background job was lost.

    `enqueue(prediction_id)` queues one job. The attempt counter only goes up
    after a job was queued, so a broker outage does not use up a prediction's
    attempts: the sweep stops at the first failure and tries again next time.
    """
    cutoff = datetime.now(UTC) - STALE_AFTER
    unprocessed = (
        Prediction.processed_at.is_(None),
        Prediction.created_at < cutoff,
    )

    # Predictions that used up their attempts are left out of the batch.
    # Otherwise, once BATCH_SIZE of them piled up (they are the oldest, so they
    # sort first), they would fill every sweep and hide newer lost work.
    stale = (
        db.query(Prediction.id)
        .filter(*unprocessed, Prediction.processing_attempts < MAX_ATTEMPTS)
        .order_by(Prediction.created_at)
        .limit(BATCH_SIZE)
        .all()
    )

    requeued = 0
    for (prediction_id,) in stale:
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

    # One summary line per sweep (not one per prediction) for the ones we have
    # given up on, so a pile of them cannot flood the log.
    stuck = (*unprocessed, Prediction.processing_attempts >= MAX_ATTEMPTS)
    gave_up = db.query(func.count(Prediction.id)).filter(*stuck).scalar()
    if gave_up:
        oldest_ids = [
            row.id
            for row in db.query(Prediction.id)
            .filter(*stuck)
            .order_by(Prediction.created_at)
            .limit(STUCK_SAMPLE)
            .all()
        ]
        logger.error(
            "%d prediction(s) are still unprocessed after %d attempts and "
            "will not be retried. Needs a look. Oldest ids: %s",
            gave_up,
            MAX_ATTEMPTS,
            oldest_ids,
        )

    if requeued:
        logger.warning("Sweeper: re-queued %d unprocessed prediction(s)", requeued)
    return {"requeued": requeued, "gave_up": gave_up}
