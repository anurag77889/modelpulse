"""
Input drift against a real database: the reference, the check, the report,
the alert. Data is synthetic but seeded, so every run sees the same numbers.
"""

import random
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from alembic import command
from alembic.config import Config
from app.config import settings
from app.models.alert import Alert
from app.models.drift import DriftReference, DriftReport
from app.models.ml_model import MLModel
from app.models.prediction import Prediction
from app.models.user import User
from app.services import drift_report_service as service
from app.services.drift_report_service import (
    ensure_reference,
    get_state,
    pin_reference,
    run_all_checks,
    run_check,
)
from tests.conftest import TestingSessionLocal

BASE = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def db(setup_database):
    session = TestingSessionLocal()
    yield session
    session.close()


def _model(db, n: int = 1) -> MLModel:
    owner = User(
        email=f"owner{n}@example.com",
        username=f"owner{n}",
        hashed_password="not-a-real-hash",
    )
    db.add(owner)
    db.commit()
    model = MLModel(
        name=f"Churn {n}",
        version="1.0.0",
        model_type="classification",
        owner_id=owner.id,
    )
    db.add(model)
    db.commit()
    db.refresh(model)
    return model


def _inputs(rng, n, mean=65.0, pro_share=0.3):
    return [
        {
            "monthly_charge": rng.gauss(mean, 10),
            "plan": "pro" if rng.random() < pro_share else "basic",
        }
        for _ in range(n)
    ]


_clock = {"next": 0}


def _seed(db, model, rows) -> list[int]:
    """Insert predictions in order, one second apart, return their ids."""
    start = BASE + timedelta(seconds=_clock["next"])
    preds = [
        Prediction(
            ml_model_id=model.id,
            input_data=row,
            prediction_output={"label": "x"},
            confidence_score=0.9,
            created_at=start + timedelta(seconds=i),
        )
        for i, row in enumerate(rows)
    ]
    _clock["next"] += len(rows) + 1
    db.add_all(preds)
    db.commit()
    return [p.id for p in preds]


@pytest.fixture(autouse=True)
def _reset_clock():
    _clock["next"] = 0


def _alerts(db, model, **filters):
    q = db.query(Alert).filter(
        Alert.ml_model_id == model.id, Alert.alert_type == "input_drift"
    )
    for k, v in filters.items():
        q = q.filter(getattr(Alert, k) == v)
    return q.order_by(Alert.id).all()


class TestBuildingTheReference:
    def test_nothing_happens_until_there_are_enough_predictions(self, db):
        model = _model(db)
        _seed(db, model, _inputs(random.Random(1), 299))

        assert run_check(db, model.id) is None

        assert db.query(DriftReference).count() == 0
        state = get_state(db, model.id)
        assert state["state"] == "collecting_baseline"
        assert (state["predictions_have"], state["predictions_need"]) == (299, 300)

    def test_reference_is_made_at_300_and_then_it_waits_for_fresh_data(self, db):
        model = _model(db)
        ids = _seed(db, model, _inputs(random.Random(1), 300))

        assert run_check(db, model.id) is None  # nothing newer to compare yet

        ref = db.query(DriftReference).one()
        assert (ref.source, ref.sample_size, ref.is_active) == ("auto", 300, True)
        assert ref.last_prediction_id == max(ids)
        state = get_state(db, model.id)
        assert state["state"] == "waiting_for_data"
        assert (state["predictions_have"], state["predictions_need"]) == (0, 100)

    def test_reference_is_the_first_300_not_the_latest(self, db):
        model = _model(db)
        ids = _seed(db, model, _inputs(random.Random(1), 450))

        report = run_check(db, model.id)

        ref = db.query(DriftReference).one()
        assert ref.last_prediction_id == ids[299]
        assert report.window_size == 150  # only the predictions after it

    def test_the_stored_profile_holds_a_summary_not_the_rows(self, db):
        model = _model(db)
        _seed(db, model, _inputs(random.Random(1), 300))
        run_check(db, model.id)

        profile = db.query(DriftReference).one().profile
        assert set(profile["features"]) == {"monthly_charge", "plan"}
        assert profile["n"] == 300
        assert "rows" not in profile

    def test_a_second_reference_cannot_be_made_while_one_is_active(self, db):
        """The database, not the code, guarantees one active reference."""
        model = _model(db)
        _seed(db, model, _inputs(random.Random(1), 300))
        run_check(db, model.id)

        other = TestingSessionLocal()
        try:
            other.add(
                DriftReference(
                    ml_model_id=model.id,
                    source="auto",
                    sample_size=1,
                    last_prediction_id=1,
                    profile={"features": {}},
                    is_active=True,
                )
            )
            with pytest.raises(IntegrityError):
                other.commit()
        finally:
            other.rollback()
            other.close()

    def test_losing_a_creation_race_returns_the_winner_and_keeps_the_transaction(
        self, db
    ):
        model = _model(db)
        _seed(db, model, _inputs(random.Random(1), 300))
        run_check(db, model.id)
        winner = db.query(DriftReference).one()

        # Pretend we looked just before the winner committed.
        real = service.get_active_reference
        with patch.object(
            service, "get_active_reference", side_effect=[None, real(db, model.id)]
        ):
            result = ensure_reference(db, model)

        assert result.id == winner.id
        assert db.query(DriftReference).count() == 1
        assert db.query(MLModel).count() == 1  # the session still works

    def test_inputs_that_cannot_be_tracked_are_reported_not_hidden(self, db):
        model = _model(db)
        rows = [{"blob": {"a": i}, "user_id": f"user-{i}"} for i in range(300)]
        _seed(db, model, rows)
        _seed(db, model, rows[:150])

        assert run_check(db, model.id) is None

        state = get_state(db, model.id)
        assert state["state"] == "no_trackable_features"
        assert state["skipped_features"] == {
            "blob": "nested",
            "user_id": "high_cardinality",
        }


class TestTheCheck:
    def _ready(self, db, window_rows):
        """A model with a 300-row reference and `window_rows` newer inputs."""
        model = _model(db)
        _seed(db, model, _inputs(random.Random(1), 300))
        run_check(db, model.id)  # creates the reference
        if window_rows:
            _seed(db, model, window_rows)
        return model

    def test_under_100_new_predictions_nothing_is_scored(self, db):
        model = self._ready(db, _inputs(random.Random(2), 99, mean=90))
        assert run_check(db, model.id) is None
        assert db.query(DriftReport).count() == 0

    def test_100_to_299_are_scored_but_never_raise_an_alert(self, db):
        model = self._ready(db, _inputs(random.Random(2), 150, mean=90))

        report = run_check(db, model.id)

        assert report.status == "drift"
        assert report.window_size == 150
        assert report.alert_eligible is False
        assert _alerts(db, model) == []

    def test_300_drifted_predictions_raise_one_alert_naming_the_feature(self, db):
        model = self._ready(db, _inputs(random.Random(2), 300, mean=90))

        report = run_check(db, model.id)

        assert report.status == "drift"
        assert report.worst_feature == "monthly_charge"
        assert report.alert_eligible is True
        feature = report.details["features"]["monthly_charge"]
        assert feature["status"] == "drift"
        assert feature["current_median"] > feature["reference_median"] + 15
        alert = _alerts(db, model)[0]
        assert alert.severity == "critical"
        assert alert.triggered_value == report.max_psi
        assert "monthly_charge" in alert.message
        assert "latest 300 predictions" in alert.message

    def test_unchanged_inputs_report_ok_and_raise_nothing(self, db):
        model = self._ready(db, _inputs(random.Random(3), 300))

        report = run_check(db, model.id)

        assert report.status in ("ok", "watch")
        assert report.max_psi < settings.DRIFT_PSI_ALERT
        assert _alerts(db, model) == []

    def test_the_window_never_overlaps_the_reference(self, db):
        """Reference rows are normal; if the window included them, drift
        would be diluted. 100 drifted rows must score as pure drift."""
        model = self._ready(db, _inputs(random.Random(2), 100, mean=90))
        report = run_check(db, model.id)
        assert report.window_size == 100
        feature = report.details["features"]["monthly_charge"]
        assert feature["current_median"] > 80  # not dragged toward 65

    def test_a_second_check_with_nothing_new_makes_no_second_report(self, db):
        model = self._ready(db, _inputs(random.Random(2), 300, mean=90))
        assert run_check(db, model.id) is not None

        assert run_check(db, model.id) is None

        assert db.query(DriftReport).count() == 1
        assert _alerts(db, model)[0].occurrence_count == 1

    def test_continuing_drift_grows_the_same_alert(self, db):
        model = self._ready(db, _inputs(random.Random(2), 300, mean=90))
        run_check(db, model.id)
        _seed(db, model, _inputs(random.Random(4), 100, mean=90))

        run_check(db, model.id)

        alerts = _alerts(db, model)
        assert len(alerts) == 1
        assert alerts[0].occurrence_count == 2
        assert "latest 400 predictions" in alerts[0].message  # message refreshed
        assert db.query(DriftReport).count() == 2

    def test_after_resolving_continued_drift_opens_a_fresh_alert(self, db):
        model = self._ready(db, _inputs(random.Random(2), 300, mean=90))
        run_check(db, model.id)
        first = _alerts(db, model)[0]
        first.is_resolved = True
        db.commit()
        _seed(db, model, _inputs(random.Random(4), 100, mean=90))

        run_check(db, model.id)

        assert len(_alerts(db, model, is_resolved=False)) == 1
        assert len(_alerts(db, model)) == 2

    def test_a_feature_that_vanishes_is_drift(self, db):
        model = self._ready(db, [{"plan": "basic"} for _ in range(300)])
        report = run_check(db, model.id)
        feature = report.details["features"]["monthly_charge"]
        assert feature["status"] == "drift"
        assert feature["missing_share"] == 1.0
        assert "none present" in _alerts(db, model)[0].message

    def test_new_keys_are_listed_in_the_report(self, db):
        rows = [dict(r, brand_new=1) for r in _inputs(random.Random(3), 150)]
        model = self._ready(db, rows)
        report = run_check(db, model.id)
        assert report.details["new_features"] == ["brand_new"]


class TestRepinning:
    def _drifting(self, db):
        model = _model(db)
        _seed(db, model, _inputs(random.Random(1), 300))
        run_check(db, model.id)
        _seed(db, model, _inputs(random.Random(2), 300, mean=90))
        run_check(db, model.id)
        assert len(_alerts(db, model, is_resolved=False)) == 1
        return model

    def test_repin_retires_the_old_reference_and_keeps_it_as_history(self, db):
        model = self._drifting(db)

        new = pin_reference(db, model.id, 200)

        refs = db.query(DriftReference).order_by(DriftReference.id).all()
        assert [r.is_active for r in refs] == [False, True]
        assert new.id == refs[1].id
        assert (new.source, new.sample_size) == ("manual", 200)
        assert db.query(DriftReport).count() == 1  # old reports kept

    def test_repin_makes_the_latest_data_the_new_normal(self, db):
        model = self._drifting(db)

        new = pin_reference(db, model.id, 300)

        newest = db.query(Prediction.id).order_by(Prediction.id.desc()).first()[0]
        assert new.last_prediction_id == newest
        median = new.profile["features"]["monthly_charge"]["median"]
        assert median > 80  # the drifted data, not the original 65
        assert get_state(db, model.id)["state"] == "waiting_for_data"

    def test_repin_resolves_the_open_input_drift_alert_only(self, db):
        model = self._drifting(db)
        other_alert = Alert(
            ml_model_id=model.id,
            alert_type="drift_detected",
            message="other",
            severity="high",
        )
        db.add(other_alert)
        db.commit()

        pin_reference(db, model.id, 200)

        db.expire_all()
        assert _alerts(db, model)[0].is_resolved is True
        assert _alerts(db, model)[0].resolved_at is not None
        assert db.get(Alert, other_alert.id).is_resolved is False

    def test_repin_with_too_few_predictions_is_refused_and_changes_nothing(self, db):
        model = self._drifting(db)  # 600 predictions

        with pytest.raises(HTTPException) as err:
            pin_reference(db, model.id, 1000)

        assert err.value.status_code == 422
        assert "600" in err.value.detail
        assert db.query(DriftReference).filter_by(is_active=True).count() == 1
        assert len(_alerts(db, model, is_resolved=False)) == 1

    def test_checks_after_a_repin_use_the_new_reference(self, db):
        model = self._drifting(db)
        new = pin_reference(db, model.id, 300)
        _seed(db, model, _inputs(random.Random(5), 300, mean=90))  # same as new normal

        report = run_check(db, model.id)

        assert report.reference_id == new.id
        assert report.status in ("ok", "watch")


class TestScheduledRun:
    def test_one_models_failure_does_not_stop_the_others(self, db):
        bad, good = _model(db, 1), _model(db, 2)
        for m in (bad, good):
            _seed(db, m, _inputs(random.Random(m.id), 300))
            run_check(db, m.id)
            _seed(db, m, _inputs(random.Random(9), 300, mean=90))
        real = service.run_check

        def flaky(session, model_id):
            if model_id == bad.id:
                raise RuntimeError("boom")
            return real(session, model_id)

        with patch.object(service, "run_check", side_effect=flaky):
            summary = run_all_checks(db)

        assert summary == {"models": 2, "reports": 1, "failed": 1}
        assert db.query(DriftReport).filter_by(ml_model_id=good.id).count() == 1
        assert db.query(DriftReport).filter_by(ml_model_id=bad.id).count() == 0

    def test_models_without_predictions_are_skipped_cheaply(self, db):
        _model(db)
        assert run_all_checks(db) == {"models": 0, "reports": 0, "failed": 0}

    def test_a_model_already_being_checked_is_skipped_not_waited_for(self, db):
        model = _model(db)
        _seed(db, model, _inputs(random.Random(1), 300))
        run_check(db, model.id)
        _seed(db, model, _inputs(random.Random(2), 300, mean=90))

        holder = TestingSessionLocal()
        try:
            holder.query(MLModel).filter(MLModel.id == model.id).with_for_update().one()
            other = TestingSessionLocal()
            try:
                # If skipping were broken this would wait on the lock; the
                # timeout turns that into a failure instead of a hang.
                other.execute(text("SET lock_timeout = '2s'"))
                assert run_check(other, model.id) is None  # returns at once
                assert other.query(DriftReport).count() == 0
            finally:
                other.close()
        finally:
            holder.rollback()
            holder.close()

        assert run_check(db, model.id) is not None  # free again

    def test_task_runs_the_checks_and_closes_its_session(self):
        from app.tasks.drift_tasks import run_drift_checks_task

        with patch("app.tasks.drift_tasks.SessionLocal") as session, patch(
            "app.tasks.drift_tasks.run_all_checks", return_value={"models": 0}
        ) as run:
            assert run_drift_checks_task.run() == {"models": 0}
        run.assert_called_once_with(session.return_value)
        session.return_value.close.assert_called_once()

    def test_the_check_is_scheduled_at_the_configured_interval(self):
        from app.core.celery import celery_app

        celery_app.loader.import_default_modules()
        entry = celery_app.conf.beat_schedule["run-drift-checks"]
        assert entry["task"] == "run_drift_checks"
        assert entry["schedule"] == settings.DRIFT_CHECK_INTERVAL_SECONDS
        assert "run_drift_checks" in celery_app.tasks


class TestDatabaseShape:
    def test_deleting_a_model_deletes_its_references_and_reports(self, db):
        model = _model(db)
        _seed(db, model, _inputs(random.Random(1), 300))
        run_check(db, model.id)
        _seed(db, model, _inputs(random.Random(2), 100, mean=90))
        run_check(db, model.id)
        assert db.query(DriftReport).count() == 1

        db.delete(model)
        db.commit()

        assert db.query(DriftReference).count() == 0
        assert db.query(DriftReport).count() == 0

    def test_migration_creates_and_drops_the_tables(self, setup_database):
        cfg = Config("alembic.ini")
        command.downgrade(cfg, "f7c2a9b4d8e1")
        tables = TestingSessionLocal().execute(
            text("SELECT tablename FROM pg_tables WHERE tablename LIKE 'drift_%'")
        )
        assert tables.fetchall() == []
        command.upgrade(cfg, "head")
        tables = TestingSessionLocal().execute(
            text("SELECT tablename FROM pg_tables WHERE tablename LIKE 'drift_%'")
        )
        assert {r[0] for r in tables} == {"drift_references", "drift_reports"}
