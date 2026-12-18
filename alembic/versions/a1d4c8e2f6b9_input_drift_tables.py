"""Input drift: references and reports

Revision ID: a1d4c8e2f6b9
Revises: f7c2a9b4d8e1
Create Date: 2026-12-19 00:00:00.000000

drift_references holds, per model, a frozen summary of what its inputs
normally look like (one active at a time, enforced by a partial unique
index). drift_reports holds each comparison of recent inputs against it.

Both tables are new and empty, so nothing here needs a backfill or a
concurrent index build. They cascade with their model, like predictions and
alerts do.
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "a1d4c8e2f6b9"
down_revision: Union[str, None] = "f7c2a9b4d8e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "drift_references",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "ml_model_id",
            sa.Integer(),
            sa.ForeignKey("ml_models.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("sample_size", sa.Integer(), nullable=False),
        sa.Column("last_prediction_id", sa.Integer(), nullable=False),
        sa.Column("profile", sa.JSON(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
    )
    op.create_index(
        "uq_drift_references_one_active_per_model",
        "drift_references",
        ["ml_model_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )

    op.create_table(
        "drift_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "ml_model_id",
            sa.Integer(),
            sa.ForeignKey("ml_models.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "reference_id",
            sa.Integer(),
            sa.ForeignKey("drift_references.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("max_psi", sa.Float(), nullable=False),
        sa.Column("worst_feature", sa.String(200), nullable=True),
        sa.Column("window_size", sa.Integer(), nullable=False),
        sa.Column("window_last_prediction_id", sa.Integer(), nullable=False),
        sa.Column("alert_eligible", sa.Boolean(), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
    )
    op.create_index(
        "ix_drift_reports_ml_model_id_created_at",
        "drift_reports",
        ["ml_model_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_drift_reports_ml_model_id_created_at", table_name="drift_reports")
    op.drop_table("drift_reports")
    op.drop_index(
        "uq_drift_references_one_active_per_model", table_name="drift_references"
    )
    op.drop_table("drift_references")
