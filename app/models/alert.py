from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from .ml_model import MLModel


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        # "This model's alerts, newest first"; the prefix covers the foreign key.
        Index("ix_alerts_ml_model_id_created_at", "ml_model_id", "created_at"),
        # One OPEN alert of each type per model. A model that keeps drifting
        # grows that alert (see occurrence_count) instead of creating a new
        # one per prediction. Resolved alerts are history and may repeat. The
        # database enforces it, so two workers racing cannot both open one.
        Index(
            "uq_alerts_one_open_per_model_and_type",
            "ml_model_id",
            "alert_type",
            unique=True,
            postgresql_where=text("is_resolved = false"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)

    # e.g. "drift_detected", "low_confidence", "high_latency"
    alert_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)

    # Human-readable message
    message: Mapped[str] = mapped_column(Text, nullable=False)

    # Severity: "low", "medium", "high", "critical"
    severity: Mapped[str] = mapped_column(String(50), default="medium")

    # The metric value that triggered this alert
    triggered_value: Mapped[float] = mapped_column(Float, nullable=True)

    # How many times the problem has been seen while this alert was open, and
    # when it was last seen. created_at stays the time it first appeared.
    # The server defaults let a rolling deploy's older tasks keep inserting
    # alerts while this column set is being added.
    occurrence_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    last_triggered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )

    # Whether the alert has been acknowledged
    is_resolved: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True
    )
    resolved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Foreign key
    ml_model_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ml_models.id", ondelete="CASCADE"), nullable=False
    )

    # Relationships
    ml_model: Mapped["MLModel"] = relationship("MLModel", back_populates="alerts")
