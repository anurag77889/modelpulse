"""
Deleting a model is the database's job (ON DELETE CASCADE), and the hot
per-model lookups are served by composite indexes.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from app.services.drift_detection_service import _recent_confidences
from tests.conftest import TestingSessionLocal, engine


@pytest.fixture
def db(setup_database):
    """A session that is closed before the schema is torn down. Depending on
    setup_database fixes that order; an open transaction would otherwise block
    the teardown's DROP/ALTER statements forever."""
    session = TestingSessionLocal()
    yield session
    session.close()


def _make_model(db, owner_id: int, name: str) -> int:
    return db.execute(
        text(
            "INSERT INTO ml_models (name, version, model_type, status, "
            "drift_threshold, created_at, updated_at, owner_id) "
            "VALUES (:n, '1', 'classification', 'production', 0.5, now(), now(), "
            ":o) RETURNING id"
        ),
        {"n": name, "o": owner_id},
    ).scalar()


def _fill(db, model_id: int, predictions: int, alerts: int) -> None:
    db.execute(
        text(
            "INSERT INTO predictions (input_data, prediction_output, "
            "confidence_score, latency_ms, created_at, ml_model_id) "
            "SELECT '{}'::json, '{}'::json, random(), 1, "
            "now() - (g * interval '1 second'), :m FROM generate_series(1, :n) g"
        ),
        {"m": model_id, "n": predictions},
    )
    db.execute(
        text(
            "INSERT INTO alerts (alert_type, message, severity, is_resolved, "
            "resolved_at, created_at, ml_model_id) SELECT 'drift_detected', 'x', "
            "'high', true, now(), now() - (g * interval '1 second'), :m "
            "FROM generate_series(1, :n) g"
        ),
        {"m": model_id, "n": alerts},
    )


def _count(db, table: str, model_id: int) -> int:
    return db.execute(
        text(f"SELECT count(*) FROM {table} WHERE ml_model_id = :m"), {"m": model_id}
    ).scalar()


@pytest.fixture
def two_models(client: TestClient, registered_model: dict, db):
    """The registered model plus a second one, each with rows to keep apart."""
    owner_id = db.execute(
        text("SELECT owner_id FROM ml_models WHERE id = :m"),
        {"m": registered_model["id"]},
    ).scalar()
    first = registered_model["id"]
    second = _make_model(db, owner_id, "second")
    _fill(db, first, predictions=30, alerts=5)
    _fill(db, second, predictions=40, alerts=6)
    db.commit()
    return first, second


class TestDeleteModel:
    def test_the_database_cascades_the_delete(self, db, two_models):
        """Plain SQL, no ORM: the foreign keys themselves carry the cascade."""
        first, second = two_models

        db.execute(text("DELETE FROM ml_models WHERE id = :m"), {"m": first})
        db.commit()

        assert _count(db, "predictions", first) == 0
        assert _count(db, "alerts", first) == 0

    def test_another_models_rows_are_untouched(self, db, two_models):
        first, second = two_models

        db.execute(text("DELETE FROM ml_models WHERE id = :m"), {"m": first})
        db.commit()

        assert _count(db, "predictions", second) == 40
        assert _count(db, "alerts", second) == 6

    def test_the_endpoint_removes_everything(
        self, client: TestClient, auth_headers: dict, db, two_models
    ):
        first, second = two_models

        assert (
            client.delete(f"/models/{first}", headers=auth_headers).status_code == 204
        )

        db.expire_all()
        assert _count(db, "predictions", first) == 0
        assert _count(db, "alerts", first) == 0
        assert _count(db, "predictions", second) == 40

    def test_the_app_does_not_load_the_children_first(
        self, client: TestClient, auth_headers: dict, two_models
    ):
        """Without passive_deletes the ORM selects every prediction and alert
        into memory before deleting them (26 s and 261 MB for 100k rows)."""
        first, _ = two_models
        statements: list[str] = []

        def record(conn, cursor, statement, *args):
            statements.append(" ".join(statement.split()).upper())

        event.listen(engine, "before_cursor_execute", record)
        try:
            client.delete(f"/models/{first}", headers=auth_headers)
        finally:
            event.remove(engine, "before_cursor_execute", record)

        child_reads = [
            s
            for s in statements
            if s.startswith("SELECT")
            and ("FROM PREDICTIONS" in s or "FROM ALERTS" in s)
        ]
        assert child_reads == []


def _plan(db, run) -> str:
    """The query plan of the first SELECT that `run()` issues, with sequential
    scans disabled so a tiny test table still shows which index is preferred."""
    captured: list[tuple] = []

    def grab(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and not captured:
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", grab)
    try:
        run()
    finally:
        event.remove(engine, "before_cursor_execute", grab)

    statement, parameters = captured[0]
    with engine.connect() as conn:
        conn.exec_driver_sql("SET enable_seqscan = off")
        rows = conn.exec_driver_sql("EXPLAIN " + statement, parameters).fetchall()
    return "\n".join(row[0] for row in rows)


class TestCompositeIndexes:
    def test_drift_baseline_reads_straight_off_the_composite_index(
        self, db, two_models
    ):
        """No sort step and no walking the whole table's time index: the rows
        come out already in order for this one model."""
        from app.models.prediction import Prediction

        first, _ = two_models
        db.execute(text("ANALYZE"))
        latest = (
            db.query(Prediction)
            .filter(Prediction.ml_model_id == first)
            .order_by(Prediction.created_at.desc(), Prediction.id.desc())
            .first()
        )

        plan = _plan(db, lambda: _recent_confidences(db, latest))

        assert "ix_predictions_ml_model_id_created_at" in plan
        assert "Sort" not in plan

    def test_alert_list_uses_the_composite_index(self, db, two_models):
        from app.models.alert import Alert

        first, _ = two_models
        db.execute(text("ANALYZE"))

        plan = _plan(
            db,
            lambda: db.query(Alert)
            .filter(Alert.ml_model_id == first)
            .order_by(Alert.created_at.desc())
            .limit(50)
            .all(),
        )

        assert "ix_alerts_ml_model_id_created_at" in plan
        assert "Sort" not in plan

    def test_the_narrow_prediction_index_is_kept_for_counting(self, db):
        """Counting a big model's rows is an index-only scan of this narrow
        index; with only the wide composite it falls back to a table scan
        (about 4x slower on a 200k-row model)."""
        indexes = {
            row[0]
            for row in db.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'predictions'")
            )
        }
        assert "ix_predictions_ml_model_id" in indexes
        assert "ix_predictions_ml_model_id_created_at" in indexes

    def test_the_redundant_alerts_index_is_gone(self, db):
        indexes = {
            row[0]
            for row in db.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'alerts'")
            )
        }
        assert "ix_alerts_ml_model_id" not in indexes
        assert "ix_alerts_ml_model_id_created_at" in indexes
