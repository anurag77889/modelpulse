from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from .ml_model import MLModel


class DriftReference(Base):
    """
    A frozen snapshot of what one model's inputs normally look like.

    Only a summary is kept (bucket edges and shares per feature), never the
    raw rows. Re-pinning makes a new row and retires the old one, which stays
    as history.
    """

    __tablename__ = "drift_references"
    __table_args__ = (
        # One active reference per model, enforced by the database so two
        # workers creating one at the same moment cannot both win.
        Index(
            "uq_drift_references_one_active_per_model",
            "ml_model_id",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ml_model_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ml_models.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    # "auto" (built from the model's first predictions) or "manual" (re-pinned)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False)
    # The newest prediction the reference covers. The current window only
    # looks at predictions after this, so the two never overlap.
    last_prediction_id: Mapped[int] = mapped_column(Integer, nullable=False)
    profile: Mapped[dict] = mapped_column(JSON, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    ml_model: Mapped["MLModel"] = relationship(
        "MLModel", back_populates="drift_references"
    )


class DriftReport(Base):
    """One scheduled (or on-demand) comparison of recent inputs to a reference."""

    __tablename__ = "drift_reports"
    __table_args__ = (
        # "This model's reports, newest first".
        Index("ix_drift_reports_ml_model_id_created_at", "ml_model_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ml_model_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ml_models.id", ondelete="CASCADE"), nullable=False
    )
    reference_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("drift_references.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    # Worst feature decides: "ok", "watch" or "drift"
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    max_psi: Mapped[float] = mapped_column(Float, nullable=False)
    worst_feature: Mapped[str | None] = mapped_column(String(200), nullable=True)
    window_size: Mapped[int] = mapped_column(Integer, nullable=False)
    # The newest prediction in the window; a check with nothing newer is skipped.
    window_last_prediction_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # Windows below the alert minimum are scored but never raise an alert.
    alert_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # {"features": {name: {...}}, "new_features": [...]}
    details: Mapped[dict] = mapped_column(JSON, nullable=False)

    ml_model: Mapped["MLModel"] = relationship(
        "MLModel", back_populates="drift_reports"
    )
