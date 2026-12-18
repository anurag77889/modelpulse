from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.config import settings


class PinReferenceRequest(BaseModel):
    """Re-pin the reference from the model's latest predictions."""

    sample_size: int = Field(
        default=settings.DRIFT_REFERENCE_SIZE,
        ge=settings.DRIFT_REFERENCE_MIN,
        le=settings.DRIFT_REFERENCE_MAX,
        description="How many of the latest predictions become the new normal",
    )


class DriftReferenceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    source: Literal["auto", "manual"]
    sample_size: int
    last_prediction_id: int
    is_active: bool


class DriftFeatureResult(BaseModel):
    kind: Literal["numeric", "categorical"]
    psi: float
    status: Literal["ok", "watch", "drift"]
    missing_share: float
    unexpected_type: int
    # numeric features
    reference_median: Optional[float] = None
    current_median: Optional[float] = None
    # categorical features
    top_shift: Optional[dict[str, Any]] = None


class DriftReportSummary(BaseModel):
    """A report without its full per-feature detail, for history lists."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    status: Literal["ok", "watch", "drift"]
    max_psi: float
    worst_feature: Optional[str]
    window_size: int
    alert_eligible: bool


class DriftReportResponse(DriftReportSummary):
    features: dict[str, DriftFeatureResult]
    new_features: list[str]


class DriftReportListResponse(BaseModel):
    total: int
    items: list[DriftReportSummary]


class DriftStateResponse(BaseModel):
    state: Literal[
        "collecting_baseline",
        "waiting_for_data",
        "monitoring",
        "no_trackable_features",
    ]
    reference: Optional[DriftReferenceResponse] = None
    # Progress toward the next step ("have of need" predictions), when waiting
    predictions_have: Optional[int] = None
    predictions_need: Optional[int] = None
    # Inputs the reference could not track, and why
    skipped_features: dict[str, str] = Field(default_factory=dict)
    latest_report: Optional[DriftReportResponse] = None
