"""Composite indexes for per-model lookups, and database-level cascade delete

Revision ID: c3a8f1d5e7b2
Revises: b7e1c4d9a2f6
Create Date: 2026-12-05 00:00:00.000000

Every read of predictions and alerts is "this model's rows, newest first".
A composite (ml_model_id, created_at) index answers that by reading only the
rows it returns; the old separate indexes made the database walk the whole
table's time index and throw away other models' rows.

Deleting a model used to load every prediction and alert into Python and
delete them in a batch. With ON DELETE CASCADE the database does it in one
statement.

The single-column predictions index is deliberately kept: counting one
model's predictions (the list endpoint's total) is an index-only scan of
that narrow 2 MB index, but falls back to scanning the table when only the
16 MB composite exists (measured: roughly 4x slower on a 200k-row model).
The alerts one is dropped, since an alert count per model stays small.

Indexes are built CONCURRENTLY so a large table keeps accepting writes, and
the new foreign keys are added NOT VALID then validated, which holds a much
lighter lock than checking every row while writes are blocked.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3a8f1d5e7b2"
down_revision: Union[str, None] = "b7e1c4d9a2f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (table, new composite index, old single-column index to drop, or None)
_TABLES = (
    ("predictions", "ix_predictions_ml_model_id_created_at", None),
    ("alerts", "ix_alerts_ml_model_id_created_at", "ix_alerts_ml_model_id"),
)


def _replace_foreign_key(table: str, on_delete: str | None) -> None:
    """Swap the model foreign key for one with (or without) ON DELETE CASCADE."""
    name = f"{table}_ml_model_id_fkey"
    action = f" ON DELETE {on_delete}" if on_delete else ""
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    op.execute(
        f"ALTER TABLE {table} ADD CONSTRAINT {name} "
        f"FOREIGN KEY (ml_model_id) REFERENCES ml_models (id){action} NOT VALID"
    )
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def upgrade() -> None:
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction.
    with op.get_context().autocommit_block():
        for table, composite, _ in _TABLES:
            op.create_index(
                composite,
                table,
                (
                    ["ml_model_id", "created_at", "id"]
                    if table == "predictions"
                    else ["ml_model_id", "created_at"]
                ),
                postgresql_concurrently=True,
            )

    for table, _, old_index in _TABLES:
        if old_index:
            # The composite starts with ml_model_id, so it serves every
            # lookup this one did.
            op.drop_index(old_index, table_name=table)
        _replace_foreign_key(table, "CASCADE")


def downgrade() -> None:
    for table, _, old_index in _TABLES:
        _replace_foreign_key(table, None)
        if old_index:
            op.create_index(old_index, table, ["ml_model_id"])

    with op.get_context().autocommit_block():
        for table, composite, _ in _TABLES:
            op.drop_index(composite, table_name=table, postgresql_concurrently=True)
