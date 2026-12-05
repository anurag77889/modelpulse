"""One open alert per model and type, with an occurrence count

Revision ID: e5b9d2a47c13
Revises: c3a8f1d5e7b2
Create Date: 2026-12-05 00:00:00.000000

A drifting model used to raise a new alert for every drifting prediction.
Now there is one open alert per (model, type) that counts how often the
problem has been seen and when it was last seen. The database enforces it
with a partial unique index, so concurrent workers cannot open two.

Databases that already hold several open alerts for one model would make that
index fail to build, so those are folded first: the newest open alert is kept
and takes the pile's count, worst severity and highest value; the older ones
are marked resolved and stay as history. Nothing is deleted.

The new columns carry server defaults, so tasks still running the previous
release during a rolling deploy can keep inserting alerts.
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5b9d2a47c13"
down_revision: Union[str, None] = "c3a8f1d5e7b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX = "uq_alerts_one_open_per_model_and_type"

# Severity as a number so the worst of a pile can be taken with max(), and back.
_RANK = (
    "CASE severity WHEN 'low' THEN 1 WHEN 'medium' THEN 2 "
    "WHEN 'high' THEN 3 WHEN 'critical' THEN 4 ELSE 0 END"
)
_NAME = (
    "CASE {r} WHEN 1 THEN 'low' WHEN 2 THEN 'medium' "
    "WHEN 3 THEN 'high' WHEN 4 THEN 'critical' END"
)


def upgrade() -> None:
    op.add_column(
        "alerts",
        sa.Column("occurrence_count", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "alerts",
        sa.Column(
            "last_triggered_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    # An alert that already exists was last seen when it was created.
    op.execute("UPDATE alerts SET last_triggered_at = created_at")

    # 1. The newest open alert of each (model, type) takes over the pile.
    op.execute(
        f"""
        WITH piles AS (
            SELECT id,
                   row_number() OVER w AS newest_first,
                   count(*)     OVER g AS pile_size,
                   max({_RANK}) OVER g AS worst,
                   max(triggered_value) OVER g AS highest
            FROM alerts
            WHERE is_resolved = false
            WINDOW g AS (PARTITION BY ml_model_id, alert_type),
                   w AS (g ORDER BY created_at DESC, id DESC)
        )
        UPDATE alerts a
        SET occurrence_count = p.pile_size,
            severity = {_NAME.format(r="p.worst")},
            triggered_value = p.highest
        FROM piles p
        WHERE a.id = p.id AND p.newest_first = 1 AND p.pile_size > 1
        """
    )
    # 2. Every older open alert that has a newer open sibling becomes history.
    op.execute(
        """
        UPDATE alerts a
        SET is_resolved = true, resolved_at = now()
        WHERE a.is_resolved = false
          AND EXISTS (
              SELECT 1 FROM alerts b
              WHERE b.ml_model_id = a.ml_model_id
                AND b.alert_type = a.alert_type
                AND b.is_resolved = false
                AND (b.created_at, b.id) > (a.created_at, a.id)
          )
        """
    )

    # CREATE INDEX CONCURRENTLY cannot run inside a transaction.
    with op.get_context().autocommit_block():
        op.create_index(
            INDEX,
            "alerts",
            ["ml_model_id", "alert_type"],
            unique=True,
            postgresql_where=sa.text("is_resolved = false"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(INDEX, table_name="alerts", postgresql_concurrently=True)
    op.drop_column("alerts", "last_triggered_at")
    op.drop_column("alerts", "occurrence_count")
