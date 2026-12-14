from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Index, Integer, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from .ml_model import MLModel


class Prediction(Base):
    __tablename__ = "predictions"
    __table_args__ = (
        # Every read is "this model's rows, newest first". Read backwards, this
        # also serves ORDER BY created_at DESC, id DESC (the drift baseline).
        Index(
            "ix_predictions_ml_model_id_created_at", "ml_model_id", "created_at", "id"
        ),
        # The sweeper only ever asks "which predictions are still unprocessed?".
        # Almost every row is processed, so this index stays tiny.
        Index(
            "ix_predictions_unprocessed",
            "created_at",
            postgresql_where=text("processed_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)

    # The input features sent to the model (stored as JSON)
    input_data: Mapped[dict] = mapped_column(JSON, nullable=False)

    # What the model predicted
    prediction_output: Mapped[dict] = mapped_column(JSON, nullable=False)

    # Ground truth label (filled in later when available)
    actual_output: Mapped[dict] = mapped_column(JSON, nullable=True)

    # Confidence score of the prediction (0.0 to 1.0)
    confidence_score: Mapped[float] = mapped_column(Float, nullable=True)

    # Drift score computed by background task
    drift_score: Mapped[float] = mapped_column(Float, nullable=True)

    # Set once the background job has fully dealt with this prediction (score
    # saved and alert recorded, in one transaction). NULL means "not done yet",
    # which is what lets a retry skip finished work and the sweeper find lost work.
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # How many times the sweeper has re-queued this prediction (capped).
    processing_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    # Latency in milliseconds
    latency_ms: Mapped[float] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True
    )

    # Foreign key
    ml_model_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("ml_models.id", ondelete="CASCADE"),
        nullable=False,
        # Kept alongside the composite on purpose: counting one model's rows
        # is an index-only scan of this narrow index, but a table scan
        # (about 4x slower on a 200k-row model) with only the wide composite.
        index=True,
    )

    # Relationships
    ml_model: Mapped["MLModel"] = relationship("MLModel", back_populates="predictions")
