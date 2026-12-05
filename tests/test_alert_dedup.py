"""
A model that keeps drifting has ONE open drift alert that grows, not a new
alert for every drifting prediction.
"""

import threading
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from alembic import command
from alembic.config import Config
from app.models.alert import Alert
from app.models.ml_model import MLModel
from app.services.drift_detection_service import record_drift_alert, run_drift_detection
from tests.conftest import TestingSessionLocal, engine
from tests.test_drift_detection import _seed_model, _seed_prediction

BASE = datetime(2026, 1, 1, tzinfo=UTC)
# A steady model: confidence wobbles around 0.9.
STEADY = [0.90, 0.91, 0.89, 0.92, 0.88, 0.93, 0.87, 0.94, 0.86, 0.95]


def _alerts(db, model_id: int, **filters) -> list[Alert]:
    query = db.query(Alert).filter(Alert.ml_model_id == model_id)
    for column, value in filters.items():
        query = query.filter(getattr(Alert, column) == value)
    return query.order_by(Alert.id).all()


class TestOneOpenAlertPerModel:
    def test_every_drifting_prediction_updates_one_alert(self, setup_database):
        """A long steady history, then a run of bad predictions: previously
        one alert each, now one alert that counts them."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)
            for i in range(40):
                _seed_prediction(
                    db, model.id, STEADY[i % 10], BASE + timedelta(minutes=i)
                )

            bad_ids = []
            for i in range(8):
                prediction = _seed_prediction(
                    db, model.id, 0.10, BASE + timedelta(hours=1, minutes=i)
                )
                run_drift_detection(db, prediction.id, model.id)
                bad_ids.append(prediction.id)

            alerts = _alerts(db, model.id, alert_type="drift_detected")
            assert len(alerts) == 1
            assert alerts[0].occurrence_count == 8
            assert alerts[0].is_resolved is False
            assert alerts[0].severity == "critical"
        finally:
            db.close()

    def test_severity_only_ever_gets_worse(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)

            record_drift_alert(db, model, prediction_id=1, drift_score=0.6)  # high
            record_drift_alert(db, model, prediction_id=2, drift_score=0.9)  # critical
            record_drift_alert(db, model, prediction_id=3, drift_score=0.55)  # high

            (alert,) = _alerts(db, model.id)
            assert alert.severity == "critical"
            assert alert.triggered_value == pytest.approx(0.9)
            assert alert.occurrence_count == 3
        finally:
            db.close()

    def test_last_triggered_moves_forward_and_created_at_does_not(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)

            record_drift_alert(db, model, prediction_id=1, drift_score=0.6)
            (first,) = _alerts(db, model.id)
            opened_at, first_seen = first.created_at, first.last_triggered_at

            record_drift_alert(db, model, prediction_id=2, drift_score=0.6)
            db.expire_all()
            (alert,) = _alerts(db, model.id)

            assert alert.created_at == opened_at
            assert alert.last_triggered_at > first_seen
        finally:
            db.close()

    def test_resolving_lets_a_new_alert_open(self, setup_database):
        """The alert is the open problem. Once someone resolves it, drift that
        carries on is a new problem and must be visible again."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)

            record_drift_alert(db, model, prediction_id=1, drift_score=0.6)
            (first,) = _alerts(db, model.id)
            first.is_resolved = True
            first.resolved_at = datetime.now(UTC)
            db.commit()

            record_drift_alert(db, model, prediction_id=2, drift_score=0.6)

            alerts = _alerts(db, model.id)
            assert [a.is_resolved for a in alerts] == [True, False]
            assert [a.occurrence_count for a in alerts] == [1, 1]
        finally:
            db.close()

    def test_each_model_gets_its_own_alert(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)
            other = MLModel(
                name="Other",
                version="1",
                model_type="classification",
                drift_threshold=0.5,
                owner_id=model.owner_id,
            )
            db.add(other)
            db.commit()
            db.refresh(other)

            record_drift_alert(db, model, prediction_id=1, drift_score=0.6)
            record_drift_alert(db, other, prediction_id=2, drift_score=0.6)

            assert len(_alerts(db, model.id)) == 1
            assert len(_alerts(db, other.id)) == 1
        finally:
            db.close()


class TestDatabaseEnforcesIt:
    """The rule lives in the database (a partial unique index), so it holds
    even when two workers race or someone writes SQL directly."""

    def _insert(self, db, model_id: int, resolved: bool, alert_type="drift_detected"):
        db.execute(
            text(
                "INSERT INTO alerts (alert_type, message, severity, is_resolved, "
                "created_at, ml_model_id) VALUES (:t, 'x', 'high', :r, now(), :m)"
            ),
            {"t": alert_type, "r": resolved, "m": model_id},
        )

    def test_a_second_open_alert_of_the_same_type_is_rejected(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)
            self._insert(db, model.id, resolved=False)
            db.commit()

            with pytest.raises(IntegrityError):
                self._insert(db, model.id, resolved=False)
                db.commit()
        finally:
            db.rollback()
            db.close()

    def test_resolved_history_and_other_types_are_allowed(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)
            self._insert(db, model.id, resolved=False)
            self._insert(db, model.id, resolved=True)
            self._insert(db, model.id, resolved=True)
            self._insert(db, model.id, resolved=False, alert_type="high_latency")
            db.commit()

            assert len(_alerts(db, model.id)) == 4
        finally:
            db.close()

    def test_simultaneous_workers_still_make_exactly_one_alert(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)
            model_id = model.id
        finally:
            db.close()

        workers = 8
        barrier = threading.Barrier(workers)
        errors: list[Exception] = []

        def work(prediction_id: int):
            session = TestingSessionLocal()
            try:
                m = session.get(MLModel, model_id)
                barrier.wait(timeout=10)
                record_drift_alert(session, m, prediction_id, drift_score=0.8)
            except Exception as error:  # pragma: no cover - failure path
                errors.append(error)
            finally:
                session.close()

        threads = [threading.Thread(target=work, args=(i,)) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert errors == []
        db = TestingSessionLocal()
        try:
            (alert,) = _alerts(db, model_id)
            assert alert.occurrence_count == workers
        finally:
            db.close()


class TestAlertApi:
    def test_the_api_shows_how_often_and_how_recently(
        self,
        client: TestClient,
        auth_headers: dict,
        registered_model: dict,
        setup_database,
    ):
        db = TestingSessionLocal()
        try:
            model = db.get(MLModel, registered_model["id"])
            for i in range(3):
                record_drift_alert(db, model, prediction_id=i, drift_score=0.7)
        finally:
            db.close()

        response = client.get(
            f"/models/{registered_model['id']}/alerts/", headers=auth_headers
        )

        (item,) = response.json()["items"]
        assert item["occurrence_count"] == 3
        assert item["last_triggered_at"] is not None


class TestThresholdDefault:
    def test_new_models_default_to_half(self, client: TestClient, auth_headers: dict):
        """0.05 is a tenth of one 'normal wobble', so nearly every prediction
        counted as drift. 0.5 is two wobbles away, the 'high' severity line."""
        response = client.post(
            "/models/",
            json={"name": "m", "version": "1", "model_type": "classification"},
            headers=auth_headers,
        )
        assert response.status_code == 201
        assert response.json()["drift_threshold"] == 0.5

    def test_an_explicit_threshold_is_still_honoured(
        self, client: TestClient, registered_model: dict
    ):
        assert registered_model["drift_threshold"] == 0.05


class TestMigrationMergesExistingDuplicates:
    """Databases that already hold several open alerts per model must upgrade
    cleanly: the pile is folded into one alert, the rest kept as history."""

    def test_existing_open_alerts_are_merged(self, setup_database):
        cfg = Config("alembic.ini")
        command.downgrade(cfg, "c3a8f1d5e7b2")  # the schema before this change

        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (email, username, hashed_password, "
                    "is_active, is_superuser, created_at) "
                    "VALUES ('m@example.com','merge','x',true,false,now())"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO ml_models (name, version, model_type, status, "
                    "drift_threshold, created_at, updated_at, owner_id) "
                    "SELECT 'm','1','classification','production',0.5,now(),now(),id "
                    "FROM users"
                )
            )
            for hours_ago, severity, value in (
                (3, "low", 0.2),
                (2, "critical", 0.9),
                (1, "medium", 0.4),
            ):
                conn.execute(
                    text(
                        "INSERT INTO alerts (alert_type, message, severity, "
                        "triggered_value, is_resolved, created_at, ml_model_id) "
                        "SELECT 'drift_detected', 'x', :s, :v, false, "
                        "now() - make_interval(hours => :h), id FROM ml_models"
                    ),
                    {"s": severity, "v": value, "h": hours_ago},
                )

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT is_resolved, occurrence_count, severity, triggered_value, "
                    "last_triggered_at = created_at AS last_is_own_created, "
                    "resolved_at IS NOT NULL AS has_resolved_at, created_at "
                    "FROM alerts ORDER BY created_at"
                )
            ).fetchall()

        assert len(rows) == 3  # nothing deleted
        open_rows = [r for r in rows if not r.is_resolved]
        assert len(open_rows) == 1
        kept = open_rows[0]
        assert kept.created_at == max(r.created_at for r in rows)  # the newest
        assert kept.occurrence_count == 3
        assert kept.severity == "critical"  # the worst of the three
        assert kept.triggered_value == pytest.approx(0.9)  # the highest
        assert all(r.has_resolved_at for r in rows if r.is_resolved)
