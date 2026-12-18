from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.core.dependencies import require_scopes
from app.database import get_db
from app.limiter import limiter
from app.models.drift import DriftReport
from app.models.user import User
from app.schemas.drift import (
    DriftReferenceResponse,
    DriftReportListResponse,
    DriftReportResponse,
    DriftStateResponse,
    PinReferenceRequest,
)
from app.services.drift_report_service import get_state, pin_reference, run_check
from app.services.model_service import get_model_for_user

router = APIRouter(prefix="/models/{model_id}/drift", tags=["Drift"])


def _report_out(report: DriftReport | None) -> DriftReportResponse | None:
    if report is None:
        return None
    return DriftReportResponse(
        id=report.id,
        created_at=report.created_at,
        status=report.status,
        max_psi=report.max_psi,
        worst_feature=report.worst_feature,
        window_size=report.window_size,
        alert_eligible=report.alert_eligible,
        features=report.details["features"],
        new_features=report.details["new_features"],
    )


def _state_out(db: Session, model_id: int) -> DriftStateResponse:
    state = get_state(db, model_id)
    state["latest_report"] = _report_out(state["latest_report"])
    return DriftStateResponse.model_validate(state)


@router.get("/", response_model=DriftStateResponse)
def drift_state(
    model_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_scopes("models:read")),
):
    """
    Where input-drift monitoring stands for this model: still collecting a
    baseline, waiting for fresh data, or monitoring (with the latest report).
    """
    get_model_for_user(db, model_id, current_user.id)
    return _state_out(db, model_id)


@router.get("/reports", response_model=DriftReportListResponse)
def drift_reports(
    model_id: int,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_scopes("models:read")),
):
    """Past drift reports, newest first."""
    get_model_for_user(db, model_id, current_user.id)
    query = db.query(DriftReport).filter(DriftReport.ml_model_id == model_id)
    return {
        "total": query.count(),
        "items": query.order_by(DriftReport.created_at.desc(), DriftReport.id.desc())
        .offset(skip)
        .limit(limit)
        .all(),
    }


@router.post("/reference", response_model=DriftReferenceResponse, status_code=201)
def pin_drift_reference(
    model_id: int,
    payload: PinReferenceRequest | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_scopes("models:write")),
):
    """
    Re-pin the reference: the model's latest predictions become the new
    "normal" (use after retraining). The open input-drift alert is resolved,
    because it was measured against the old baseline.
    """
    get_model_for_user(db, model_id, current_user.id)
    size = (payload or PinReferenceRequest()).sample_size
    return pin_reference(db, model_id, size)


@router.post("/check", response_model=DriftStateResponse)
@limiter.limit("5/minute")
def run_drift_check_now(
    request: Request,
    model_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_scopes("models:write")),
):
    """
    Run the drift check now instead of waiting for the scheduled run.
    Returns the same view as GET, after the check.
    """
    get_model_for_user(db, model_id, current_user.id)
    run_check(db, model_id)
    return _state_out(db, model_id)
