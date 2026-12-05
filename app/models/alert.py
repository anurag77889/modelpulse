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
