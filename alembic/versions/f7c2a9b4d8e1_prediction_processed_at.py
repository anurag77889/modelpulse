"""Track whether each prediction has been processed

Revision ID: f7c2a9b4d8e1
Revises: e5b9d2a47c13
Create Date: 2026-12-09 00:00:00.000000

Scoring runs in a background job. If that job was lost (broker down at the
wrong moment, worker killed) the prediction stayed unscored forever and nobody
could tell. `processed_at` records completion, `processing_attempts` counts
re-queues, and a small partial index lets a sweeper find the unfinished ones.

Rows that exist before this migration are marked processed (at their creation
time): they were handled by the old code, and re-scoring all history would
flood the queue and could re-raise alerts.

processing_attempts has a server default so tasks still running the previous
release during a rolling deploy can keep inserting predictions.
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "f7c2a9b4d8e1"
down_revision: Union[str, None] = "e5b9d2a47c13"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX = "ix_predictions_unprocessed"


def upgrade() -> None:
    op.add_column(
        "predictions",
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "predictions",
        sa.Column(
            "processing_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    # Existing history counts as processed.
    op.execute("UPDATE predictions SET processed_at = created_at")

    with op.get_context().autocommit_block():
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} "
            "ON predictions (created_at) WHERE processed_at IS NULL"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    op.drop_column("predictions", "processing_attempts")
    op.drop_column("predictions", "processed_at")
