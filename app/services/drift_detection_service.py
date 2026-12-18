import logging
import statistics
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import and_, case, func, or_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import settings
from app.models.alert import Alert
from app.models.ml_model import MLModel
from app.models.prediction import Prediction

logger = logging.getLogger(__name__)

# How many earlier predictions describe "normal", and the fewest we need
# before we trust that picture enough to score anything.
BASELINE_WINDOW = 100
MIN_BASELINE_SIZE = 10

# The median absolute deviation (MAD) is a measure of wobble that one odd
# result cannot distort. Multiplying by this makes it comparable to a standard
# deviation for bell-shaped data, so "2 wobbles away" keeps its usual meaning.
_MAD_TO_STD = 1.4826


def _compute_drift_score(
    current_value: float,
    baseline_center: float,
    baseline_scale: float,
) -> float:
    """
    Score how unusual `current_value` is, from 0 (typical) to 1 (extreme).

    z = |current - center| / scale says how many "normal wobbles" away the
    value is. The score is z / (z + 2), which squeezes z into 0-1:

        z=1 -> 0.33   z=2 -> 0.50   z=3 -> 0.60   z=5 -> 0.71   z=10 -> 0.83

    The wobble is never allowed below settings.DRIFT_MIN_SCALE. Without that
    floor, a model whose results never vary has a wobble of exactly 0, there
    is nothing to compare against, and every change would score 0. A tiny but
    non-zero wobble has the opposite problem: harmless differences would look
    enormous.
    """
    scale = max(baseline_scale, settings.DRIFT_MIN_SCALE)
    z_score = abs(current_value - baseline_center) / scale
    drift = z_score / (z_score + 2)
    return round(min(drift, 1.0), 4)


def _prior_predictions_filter(prediction: Prediction):
    """
    Predictions on the same model, with a confidence score, logged
    strictly before `prediction` (ties on created_at broken by id).

    Drift is scored by a background worker that may run long after the
    prediction was logged, so "every other prediction" would let later
    predictions leak into the baseline.
    """
    return and_(
        Prediction.ml_model_id == prediction.ml_model_id,
        Prediction.confidence_score.is_not(None),
        or_(
            Prediction.created_at < prediction.created_at,
            and_(
                Prediction.created_at == prediction.created_at,
                Prediction.id < prediction.id,
            ),
        ),
    )


def _recent_confidences(
    db: Session,
    prediction: Prediction,
    window: int = BASELINE_WINDOW,
) -> list[float]:
    """
    The confidence scores of the `window` predictions logged just before
    `prediction`, newest first. Ties on created_at are broken by id so the
    same prediction always gets the same window.
    """
    rows = (
        db.query(Prediction.confidence_score)
        .filter(_prior_predictions_filter(prediction))
        .order_by(Prediction.created_at.desc(), Prediction.id.desc())
        .limit(window)
        .all()
    )
    return [row[0] for row in rows]


def _baseline_from_values(values: Sequence[float]) -> tuple[float, float]:
    """
    Describe "normal" as (center, wobble) from recent confidence scores,
    using the middle value (median) and the median absolute deviation
    instead of the average and standard deviation.

    An average is dragged around by extreme values: a single old result of
    0.10 among a hundred results near 0.90 inflates the standard deviation,
    which then makes real problems look small for the next 100 predictions.
    The median ignores such outliers. Needs at least one value.
    """
    center = statistics.median(values)
    mad = statistics.median([abs(value - center) for value in values])
    return center, mad * _MAD_TO_STD


# Worst last. An open alert's severity only ever moves up this list.
_SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}


def _severity_for(drift_score: float) -> str:
    if drift_score >= 0.75:
        return "critical"
    if drift_score >= 0.5:
        return "high"
    if drift_score >= 0.25:
        return "medium"
    return "low"


def _severity_rank(column):
    """SQL expression turning a severity column into its rank (low=1 .. 4)."""
    return case(
        *[(column == name, rank) for name, rank in _SEVERITY_RANK.items()],
        else_=0,
    )


def record_drift_alert(
    db: Session,
    model: MLModel,
    prediction_id: int,
    drift_score: float,
    commit: bool = True,
) -> None:
    """
    Raise the model's drift alert, or add to the one that is already open.

    A model that keeps drifting has one open alert that grows (how many
    times, when last, how bad), not a new alert for every prediction. When
    someone resolves it, drift that carries on opens a fresh one.

    This is one INSERT ... ON CONFLICT statement against a partial unique
    index (one open alert per model and type), so it is atomic: two workers
    scoring predictions at the same moment cannot both open an alert, and
    neither update is lost.

    Pass commit=False to make the alert part of a larger transaction (the
    caller commits).
    """
    severity = _severity_for(drift_score)
    occurrences = record_alert(
        db,
        model,
        alert_type="drift_detected",
        severity=severity,
        value=drift_score,
        message=(
            f"Drift detected on model '{model.name}' v{model.version}. "
            f"Drift score {drift_score:.4f} exceeds threshold "
            f"{model.drift_threshold:.4f}. "
            f"Prediction ID: {prediction_id}."
        ),
        commit=commit,
    )

    if occurrences == 1:
        logger.warning(
            f"[DriftAlert] opened model_id={model.id} "
            f"prediction_id={prediction_id} drift={drift_score} severity={severity}"
        )
    else:
        logger.info(
            f"[DriftAlert] model_id={model.id} prediction_id={prediction_id} "
            f"drift={drift_score} added to open alert (seen {occurrences}x)"
        )


def record_alert(
    db: Session,
    model: MLModel,
    *,
    alert_type: str,
    severity: str,
    message: str,
    value: float,
    commit: bool = True,
    refresh_message: bool = False,
) -> int:
    """
    Open the model's alert of this type, or add to the one already open.
    Returns how many times it has now been seen (1 means it was just opened).

    One INSERT ... ON CONFLICT against the partial unique index (one open
    alert per model and type), so concurrent callers cannot open two and no
    update is lost. The count only goes up, severity only gets worse, and the
    value kept is the highest seen.

    refresh_message replaces the stored message with the newest one, for
    alerts whose text names what is wrong right now.
    """
    now = datetime.now(UTC)
    insert_alert = insert(Alert).values(
        alert_type=alert_type,
        message=message,
        severity=severity,
        triggered_value=value,
        ml_model_id=model.id,
        occurrence_count=1,
        last_triggered_at=now,
        created_at=now,
        is_resolved=False,
    )
    new = insert_alert.excluded
    changes = {
        "occurrence_count": Alert.occurrence_count + 1,
        "last_triggered_at": new.last_triggered_at,
        "triggered_value": func.greatest(Alert.triggered_value, new.triggered_value),
        "severity": case(
            (
                _severity_rank(new.severity) > _severity_rank(Alert.severity),
                new.severity,
            ),
            else_=Alert.severity,
        ),
    }
    if refresh_message:
        changes["message"] = new.message
    upsert = insert_alert.on_conflict_do_update(
        index_elements=[Alert.ml_model_id, Alert.alert_type],
        index_where=Alert.is_resolved == False,  # noqa: E712
        set_=changes,
    ).returning(Alert.occurrence_count)

    occurrences = db.execute(upsert).scalar_one()
    if commit:
        db.commit()
    return occurrences


def run_drift_detection(
    db: Session,
    prediction_id: int,
    model_id: int,
) -> None:
    """
    Main drift detection task.
    Called as a background task after every prediction is logged.

    Steps:
    1. Load the prediction
    2. Fetch the confidence of up to 100 earlier predictions; with fewer
       than 10 there is no trustworthy picture of "normal", so skip
    3. Work out what is normal (middle value and typical wobble)
    4. Score how far this prediction is from normal
    5. Update prediction.drift_score in DB
    6. Fire alert if drift > threshold
    """
    try:
        # Lock this prediction's row until we commit or roll back. If a second
        # worker gets the same prediction at the same moment (a slow job the
        # sweeper re-queued, a duplicate delivery), it waits here, then sees
        # processed_at already set and walks away. Without the lock both would
        # read "not processed yet" and both would count it.
        # populate_existing makes sure we read the row as it is now, not a
        # copy this session loaded earlier.
        prediction = (
            db.query(Prediction)
            .filter(Prediction.id == prediction_id)
            .with_for_update()
            .populate_existing()
            .first()
        )

        if not prediction:
            return

        if prediction.processed_at is not None:
            # A retry or a duplicate delivery of work that is already done.
            # Doing it again would count the same prediction twice.
            logger.info(
                f"[DriftDetector] Prediction {prediction_id} already processed."
            )
            db.rollback()  # nothing to save; release the row lock
            return

        # From here on, every way out marks the prediction processed in the
        # same transaction as its score and alert: either all of it is saved
        # or none of it is, so a retry can never double-count.
        now = datetime.now(UTC)

        if prediction.confidence_score is None:
            logger.info(
                f"[DriftDetector] Skipping prediction {prediction_id} "
                f"— no confidence score."
            )
            prediction.processed_at = now
            db.commit()
            return

        model = db.query(MLModel).filter(MLModel.id == model_id).first()
        if not model:
            db.rollback()
            return

        recent = _recent_confidences(db, prediction)

        if len(recent) < MIN_BASELINE_SIZE:
            logger.info(
                f"[DriftDetector] model_id={model_id} — only {len(recent)} "
                f"prior predictions, need {MIN_BASELINE_SIZE} to establish "
                f"baseline. Skipping."
            )
            prediction.processed_at = now
            db.commit()
            return

        center, scale = _baseline_from_values(recent)

        drift_score = _compute_drift_score(
            current_value=prediction.confidence_score,
            baseline_center=center,
            baseline_scale=scale,
        )

        prediction.drift_score = drift_score
        prediction.processed_at = now

        logger.info(
            f"[DriftDetector] pred_id={prediction_id} "
            f"drift_score={drift_score} threshold={model.drift_threshold}"
        )

        # Fire alert if drift exceeds model's configured threshold. The alert
        # and the score are committed together.
        if drift_score > model.drift_threshold:
            record_drift_alert(db, model, prediction_id, drift_score, commit=False)
        db.commit()

    except Exception:
        db.rollback()
        logger.exception(f"[DriftDetector] Failed for prediction {prediction_id}")
        raise
