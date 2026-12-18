"""
Input drift, end to end: the reference, the scheduled check, the report.

The maths lives in drift_engine (no database). This module does the database
work around it: choose which predictions form the reference or the current
window, store the results, and raise or grow the alert.
"""

from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.core.logging import logger
from app.models.alert import Alert
from app.models.drift import DriftReference, DriftReport
from app.models.ml_model import MLModel
from app.models.prediction import Prediction
from app.services.drift_detection_service import record_alert
from app.services.drift_engine import (
    build_profile,
    feature_status,
    score_window,
    severity_for_psi,
)

ALERT_TYPE = "input_drift"


# ── Reference ─────────────────────────────────────────────────────────────


def get_active_reference(db: Session, model_id: int) -> DriftReference | None:
    return (
        db.query(DriftReference)
        .filter(
            DriftReference.ml_model_id == model_id,
            DriftReference.is_active.is_(True),
        )
        .first()
    )


def _count_predictions(db: Session, model_id: int) -> int:
    return (
        db.query(func.count(Prediction.id))
        .filter(Prediction.ml_model_id == model_id)
        .scalar()
    )


def _make_reference(model_id: int, rows, source: str) -> DriftReference:
    return DriftReference(
        ml_model_id=model_id,
        source=source,
        sample_size=len(rows),
        last_prediction_id=max(r.id for r in rows),
        profile=build_profile([r.input_data for r in rows]),
        is_active=True,
    )


def ensure_reference(db: Session, model: MLModel) -> DriftReference | None:
    """
    The model's active reference, creating it from the model's first
    predictions once there are enough. None while still collecting.
    """
    existing = get_active_reference(db, model.id)
    if existing:
        return existing
    if _count_predictions(db, model.id) < settings.DRIFT_REFERENCE_SIZE:
        return None

    rows = (
        db.query(Prediction.id, Prediction.input_data)
        .filter(Prediction.ml_model_id == model.id)
        .order_by(Prediction.created_at, Prediction.id)
        .limit(settings.DRIFT_REFERENCE_SIZE)
        .all()
    )
    reference = _make_reference(model.id, rows, source="auto")
    try:
        # A savepoint: if someone else created one first, only this part is
        # undone and the caller's transaction (and its lock) survive.
        with db.begin_nested():
            db.add(reference)
            db.flush()
    except IntegrityError:
        return get_active_reference(db, model.id)
    logger.info(
        "[Drift] model_id=%s reference created from %d predictions",
        model.id,
        reference.sample_size,
    )
    return reference


def pin_reference(db: Session, model_id: int, sample_size: int) -> DriftReference:
    """
    Re-pin: make the latest `sample_size` predictions the new normal (for
    example after retraining). The old reference stays as history, and the
    open input-drift alert is resolved because it was measured against a
    baseline that no longer applies.
    """
    # Serialise with checks and other pins on this model.
    db.query(MLModel).filter(MLModel.id == model_id).with_for_update().one()

    available = _count_predictions(db, model_id)
    if available < sample_size:
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail=(
                f"Need at least {sample_size} predictions to pin a reference; "
                f"this model has {available}."
            ),
        )

    rows = (
        db.query(Prediction.id, Prediction.input_data)
        .filter(Prediction.ml_model_id == model_id)
        .order_by(Prediction.created_at.desc(), Prediction.id.desc())
        .limit(sample_size)
        .all()
    )
    db.execute(
        update(DriftReference)
        .where(
            DriftReference.ml_model_id == model_id,
            DriftReference.is_active.is_(True),
        )
        .values(is_active=False)
    )
    reference = _make_reference(model_id, rows, source="manual")
    db.add(reference)
    db.execute(
        update(Alert)
        .where(
            Alert.ml_model_id == model_id,
            Alert.alert_type == ALERT_TYPE,
            Alert.is_resolved.is_(False),
        )
        .values(is_resolved=True, resolved_at=datetime.now(UTC))
    )
    db.commit()
    db.refresh(reference)
    logger.info(
        "[Drift] model_id=%s reference re-pinned from %d predictions",
        model_id,
        sample_size,
    )
    return reference


# ── The check ─────────────────────────────────────────────────────────────


def _latest_report(
    db: Session, model_id: int, reference_id: int | None = None
) -> DriftReport | None:
    query = db.query(DriftReport).filter(DriftReport.ml_model_id == model_id)
    if reference_id is not None:
        query = query.filter(DriftReport.reference_id == reference_id)
    return query.order_by(DriftReport.created_at.desc(), DriftReport.id.desc()).first()


def _describe(name: str, result: dict) -> str:
    if result["kind"] == "numeric":
        current = result["current_median"]
        # No usable values at all (the feature vanished or changed type).
        now = "none present" if current is None else f"{current:g}"
        return (
            f"{name} (PSI {result['psi']:.2f}, median "
            f"{result['reference_median']:g} -> {now})"
        )
    shift = result["top_shift"]
    return (
        f"{name} (PSI {result['psi']:.2f}, '{shift['category']}' "
        f"{shift['reference']:.0%} -> {shift['current']:.0%})"
    )


def _alert_message(model: MLModel, ref: DriftReference, window: int, scored) -> str:
    drifted = sorted(
        ((name, r) for name, r in scored["features"].items() if r["status"] == "drift"),
        key=lambda item: -item[1]["psi"],
    )
    shown = ", ".join(_describe(n, r) for n, r in drifted[:3])
    more = f" and {len(drifted) - 3} more" if len(drifted) > 3 else ""
    return (
        f"Input drift on model '{model.name}' v{model.version}: {shown}{more}. "
        f"Compared the latest {window} predictions with a reference of "
        f"{ref.sample_size}."
    )


def run_check(db: Session, model_id: int) -> DriftReport | None:
    """
    Compare this model's newest inputs with its reference.

    Returns the new report, or None when there is nothing to do: still
    collecting a baseline, too few new predictions, nothing new since the last
    report, or another worker is already checking this model.
    """
    model = (
        db.query(MLModel)
        .filter(MLModel.id == model_id)
        .with_for_update(skip_locked=True)
        .first()
    )
    if model is None:
        db.rollback()
        return None

    reference = ensure_reference(db, model)
    if reference is None or not reference.profile["features"]:
        db.commit()
        return None

    rows = (
        db.query(Prediction.id, Prediction.input_data)
        .filter(
            Prediction.ml_model_id == model_id,
            Prediction.id > reference.last_prediction_id,
        )
        .order_by(Prediction.created_at.desc(), Prediction.id.desc())
        .limit(settings.DRIFT_WINDOW_MAX)
        .all()
    )
    if len(rows) < settings.DRIFT_WINDOW_MIN_SCORE:
        db.commit()
        return None

    newest = max(r.id for r in rows)
    previous = _latest_report(db, model_id, reference.id)
    if previous and previous.window_last_prediction_id == newest:
        db.commit()
        return None

    scored = score_window(reference.profile, [r.input_data for r in rows])
    eligible = len(rows) >= settings.DRIFT_WINDOW_MIN_ALERT
    report = DriftReport(
        ml_model_id=model_id,
        reference_id=reference.id,
        status=feature_status(scored["max_psi"]),
        max_psi=round(scored["max_psi"], 4),
        worst_feature=scored["worst_feature"],
        window_size=len(rows),
        window_last_prediction_id=newest,
        alert_eligible=eligible,
        details={
            "features": scored["features"],
            "new_features": scored["new_features"],
        },
    )
    db.add(report)

    severity = severity_for_psi(scored["max_psi"])
    if eligible and severity:
        record_alert(
            db,
            model,
            alert_type=ALERT_TYPE,
            severity=severity,
            message=_alert_message(model, reference, len(rows), scored),
            value=scored["max_psi"],
            commit=False,
            refresh_message=True,
        )

    db.commit()
    db.refresh(report)
    return report


def run_all_checks(db: Session) -> dict:
    """The scheduled job: check every model that has predictions."""
    model_ids = [
        row.id
        for row in db.query(MLModel.id).filter(
            db.query(Prediction.id)
            .filter(Prediction.ml_model_id == MLModel.id)
            .exists()
        )
    ]
    reports = failed = 0
    for model_id in model_ids:
        try:
            if run_check(db, model_id) is not None:
                reports += 1
        except Exception:
            # One model's problem must not stop the others from being checked.
            db.rollback()
            failed += 1
            logger.exception("[Drift] check failed for model_id=%s", model_id)
    return {"models": len(model_ids), "reports": reports, "failed": failed}


# ── Reading it back ───────────────────────────────────────────────────────


def get_state(db: Session, model_id: int) -> dict:
    """Where this model's drift monitoring stands, for the API."""
    reference = get_active_reference(db, model_id)

    if reference is None:
        return {
            "state": "collecting_baseline",
            "reference": None,
            "predictions_have": _count_predictions(db, model_id),
            "predictions_need": settings.DRIFT_REFERENCE_SIZE,
            "latest_report": None,
        }

    skipped = reference.profile.get("skipped", {})
    base = {
        "reference": reference,
        "skipped_features": skipped,
        "latest_report": _latest_report(db, model_id, reference.id),
    }
    if not reference.profile["features"]:
        return {**base, "state": "no_trackable_features"}

    if base["latest_report"] is None:
        new_predictions = (
            db.query(func.count(Prediction.id))
            .filter(
                Prediction.ml_model_id == model_id,
                Prediction.id > reference.last_prediction_id,
            )
            .scalar()
        )
        return {
            **base,
            "state": "waiting_for_data",
            "predictions_have": new_predictions,
            "predictions_need": settings.DRIFT_WINDOW_MIN_SCORE,
        }
    return {**base, "state": "monitoring"}
