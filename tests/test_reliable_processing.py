"""
Background processing of a prediction must be safe to repeat and impossible
to lose: finished work is never counted twice, a failure saves nothing, only
transient errors are retried, and a sweeper re-queues lost jobs.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import InterfaceError, OperationalError

from alembic import command
from alembic.config import Config
from app.models.alert import Alert
from app.models.prediction import Prediction
from app.services.drift_detection_service import run_drift_detection
from app.services.prediction_sweeper_service import (
    MAX_ATTEMPTS,
    STALE_AFTER,
    requeue_unprocessed_predictions,
)
from app.tasks.prediction_tasks import (
    TRANSIENT_ERRORS,
    process_prediction_task,
    sweep_unprocessed_predictions_task,
)
from tests.conftest import TestingSessionLocal
from tests.test_drift_detection import _seed_model, _seed_prediction

BASE = datetime(2026, 1, 1, tzinfo=UTC)
STEADY = [0.90, 0.91, 0.89, 0.92, 0.88, 0.93, 0.87, 0.94, 0.86, 0.95]


@pytest.fixture
def db(setup_database):
    session = TestingSessionLocal()
    yield session
    session.close()


def _model_with_history(db):
    model = _seed_model(db, drift_threshold=0.5)
    for i in range(20):
        p = _seed_prediction(db, model.id, STEADY[i % 10], BASE + timedelta(minutes=i))
        p.processed_at = p.created_at
    db.commit()
    return model


def _fresh(db, prediction_id) -> Prediction:
    db.expire_all()
    return db.get(Prediction, prediction_id)


class TestProcessedMarker:
    def test_scored_prediction_is_marked_processed(self, db):
        model = _model_with_history(db)
        p = _seed_prediction(db, model.id, 0.10, BASE + timedelta(hours=1))

        assert p.processed_at is None
        run_drift_detection(db, p.id, model.id)

        done = _fresh(db, p.id)
        assert done.processed_at is not None
        assert done.drift_score is not None

    def test_skipped_predictions_still_count_as_processed(self, db):
        """No confidence, or too little history: nothing to score, but they
        are finished, not lost, so the sweeper must leave them alone."""
        model = _seed_model(db)
        no_score = _seed_prediction(db, model.id, None, BASE)
        too_early = _seed_prediction(db, model.id, 0.5, BASE + timedelta(minutes=1))

        run_drift_detection(db, no_score.id, model.id)
        run_drift_detection(db, too_early.id, model.id)

        assert _fresh(db, no_score.id).processed_at is not None
        assert _fresh(db, too_early.id).processed_at is not None

    def test_running_twice_does_not_count_twice(self, db):
        """The bug this PR exists for: a retry or duplicate delivery used to
        add the same bad prediction to the alert's count again."""
        model = _model_with_history(db)
        p = _seed_prediction(db, model.id, 0.10, BASE + timedelta(hours=1))

        run_drift_detection(db, p.id, model.id)
        run_drift_detection(db, p.id, model.id)
        run_drift_detection(db, p.id, model.id)

        alerts = db.query(Alert).filter(Alert.ml_model_id == model.id).all()
        assert len(alerts) == 1
        assert alerts[0].occurrence_count == 1

    def test_failure_saves_nothing_so_a_retry_starts_clean(self, db):
        """If anything fails after the score is worked out, neither the score,
        the marker nor the alert may be saved."""
        model = _model_with_history(db)
        p = _seed_prediction(db, model.id, 0.10, BASE + timedelta(hours=1))

        with patch(
            "app.services.drift_detection_service.record_drift_alert",
            side_effect=OperationalError("stmt", {}, Exception("db went away")),
        ):
            with pytest.raises(OperationalError):
                run_drift_detection(db, p.id, model.id)

        after = _fresh(db, p.id)
        assert after.processed_at is None
        assert after.drift_score is None
        assert db.query(Alert).filter(Alert.ml_model_id == model.id).count() == 0

        # ...and the retry then succeeds exactly once.
        run_drift_detection(db, p.id, model.id)
        alert = db.query(Alert).filter(Alert.ml_model_id == model.id).one()
        assert alert.occurrence_count == 1
        assert _fresh(db, p.id).processed_at is not None


class TestRetryPolicy:
    def test_only_transient_database_errors_are_retried(self):
        assert process_prediction_task.autoretry_for == TRANSIENT_ERRORS
        assert OperationalError in TRANSIENT_ERRORS
        assert InterfaceError in TRANSIENT_ERRORS
        assert Exception not in TRANSIENT_ERRORS

    def test_a_bug_is_not_retried(self):
        assert not issubclass(ValueError, process_prediction_task.autoretry_for)
        assert not issubclass(KeyError, process_prediction_task.autoretry_for)


class TestSweeper:
    def _stale(self, db, model, minutes_old, attempts=0, processed=False):
        p = _seed_prediction(
            db, model.id, 0.9, datetime.now(UTC) - timedelta(minutes=minutes_old)
        )
        p.processing_attempts = attempts
        p.processed_at = p.created_at if processed else None
        db.commit()
        return p.id

    def test_requeues_only_old_unprocessed_predictions(self, db):
        model = _seed_model(db)
        old = self._stale(db, model, minutes_old=30)
        self._stale(db, model, minutes_old=30, processed=True)  # done
        self._stale(db, model, minutes_old=1)  # too new, may still be running
        enqueue = MagicMock()

        result = requeue_unprocessed_predictions(db, enqueue)

        enqueue.assert_called_once_with(old)
        assert result == {"requeued": 1, "gave_up": 0}
        assert _fresh(db, old).processing_attempts == 1

    def test_gives_up_after_max_attempts(self, db):
        model = _seed_model(db)
        stuck = self._stale(db, model, minutes_old=30, attempts=MAX_ATTEMPTS)
        enqueue = MagicMock()

        # (Alembic's logging setup disables caplog in migration-built tests,
        # so check the logger call itself.)
        with patch("app.services.prediction_sweeper_service.logger") as log:
            result = requeue_unprocessed_predictions(db, enqueue)

        enqueue.assert_not_called()
        assert result == {"requeued": 0, "gave_up": 1}
        assert log.error.call_args.args[1] == stuck

    def test_broker_outage_does_not_burn_attempts(self, db):
        model = _seed_model(db)
        ids = [self._stale(db, model, minutes_old=30 + i) for i in range(3)]
        enqueue = MagicMock(side_effect=ConnectionError("broker down"))

        result = requeue_unprocessed_predictions(db, enqueue)

        assert result == {"requeued": 0, "gave_up": 0}
        assert enqueue.call_count == 1  # stopped at the first failure
        assert all(_fresh(db, i).processing_attempts == 0 for i in ids)

    def test_end_to_end_lost_job_is_recovered(self, db):
        """A prediction whose job vanished is picked up by the sweeper and
        ends up scored, with its alert."""
        model = _model_with_history(db)
        lost = _seed_prediction(
            db, model.id, 0.10, datetime.now(UTC) - STALE_AFTER - timedelta(minutes=1)
        )
        assert lost.processed_at is None

        # "Queueing" runs the job inline, as a worker would.
        def run_job(prediction_id):
            run_drift_detection(db, prediction_id, model.id)

        requeue_unprocessed_predictions(db, run_job)

        assert _fresh(db, lost.id).processed_at is not None
        assert db.query(Alert).filter(Alert.ml_model_id == model.id).count() == 1

    @patch("app.tasks.prediction_tasks.requeue_unprocessed_predictions")
    @patch("app.tasks.prediction_tasks.SessionLocal")
    def test_scheduled_task_runs_the_sweep_and_closes_session(self, session, sweep):
        sweep.return_value = {"requeued": 0, "gave_up": 0}
        sweep_unprocessed_predictions_task.run()
        sweep.assert_called_once()
        session.return_value.close.assert_called_once()

    def test_sweep_is_scheduled_every_five_minutes(self):
        from app.core.celery import celery_app

        entry = celery_app.conf.beat_schedule["sweep-unprocessed-predictions"]
        assert entry["task"] == "sweep_unprocessed_predictions"
        assert entry["schedule"] == 300.0
        assert "sweep_unprocessed_predictions" in celery_app.tasks


class TestMigration:
    def test_existing_rows_become_processed_and_downgrade_is_clean(
        self, setup_database
    ):
        cfg = Config("alembic.ini")
        command.downgrade(cfg, "e5b9d2a47c13")
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            db.execute(
                __import__("sqlalchemy").text(
                    "INSERT INTO predictions (input_data, prediction_output, "
                    "ml_model_id, created_at) VALUES ('{}', '{}', :m, :t)"
                ),
                {"m": model.id, "t": BASE},
            )
            db.commit()
        finally:
            db.close()

        command.upgrade(cfg, "head")
        db = TestingSessionLocal()
        try:
            row = db.query(Prediction).one()
            assert row.processed_at == BASE
            assert row.processing_attempts == 0
        finally:
            db.close()
