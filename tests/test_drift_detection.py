from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.models.alert import Alert
from app.models.ml_model import MLModel
from app.models.prediction import Prediction
from app.models.user import User
from app.services.drift_detection_service import (
    _baseline_from_values,
    _compute_drift_score,
    _recent_confidences,
    run_drift_detection,
)
from tests.conftest import TestingSessionLocal


def _seed_model(db, drift_threshold: float = 0.05) -> MLModel:
    owner = User(
        email="drift@example.com",
        username="driftuser",
        hashed_password="not-a-real-hash",
    )
    db.add(owner)
    db.commit()
    db.refresh(owner)

    model = MLModel(
        name="Drift Model",
        version="1.0.0",
        model_type="classification",
        drift_threshold=drift_threshold,
        owner_id=owner.id,
    )
    db.add(model)
    db.commit()
    db.refresh(model)
    return model


def _seed_prediction(
    db,
    model_id: int,
    confidence: float | None,
    created_at: datetime,
) -> Prediction:
    prediction = Prediction(
        input_data={"feature": 1},
        prediction_output={"class": "a"},
        confidence_score=confidence,
        ml_model_id=model_id,
        created_at=created_at,
    )
    db.add(prediction)
    db.commit()
    db.refresh(prediction)
    return prediction


class TestComputeDriftScore:
    def test_score_bounded_between_zero_and_one(self):
        assert 0.0 <= _compute_drift_score(0.1, 0.9, 0.05) <= 1.0

    def test_score_grows_with_deviation(self):
        small = _compute_drift_score(0.85, 0.9, 0.05)
        large = _compute_drift_score(0.2, 0.9, 0.05)
        assert large > small

    def test_a_value_equal_to_normal_scores_zero(self):
        assert _compute_drift_score(0.9, 0.9, 0.0) == 0.0

    @pytest.mark.parametrize(
        "wobbles_away,expected",
        [(1, 0.3333), (2, 0.5), (3, 0.6), (5, 0.7143), (10, 0.8333)],
    )
    def test_score_for_known_distances(self, wobbles_away, expected):
        """The documented mapping: score = z / (z + 2)."""
        scale = 0.1  # comfortably above the floor
        value = 0.5 + wobbles_away * scale
        assert _compute_drift_score(value, 0.5, scale) == pytest.approx(
            expected, abs=1e-4
        )

    def test_zero_wobble_no_longer_hides_a_huge_change(self):
        """Regression: when the wobble was exactly 0 the old formula returned
        a score of 0 for every change, however large."""
        score = _compute_drift_score(0.5, 0.9, 0.0)

        assert score > 0.9  # 0.4 away, floor 0.01 -> 40 wobbles

    def test_tiny_wobble_does_not_exaggerate_harmless_differences(self):
        """Regression (over-reaction): with a wobble of 0.0001, a difference
        of one percentage point would count as 100 wobbles. The floor makes
        it one wobble."""
        score = _compute_drift_score(0.94, 0.95, 0.0001)

        assert score == pytest.approx(0.3333, abs=1e-4)

    def test_floor_comes_from_settings(self, monkeypatch):
        monkeypatch.setattr(settings, "DRIFT_MIN_SCALE", 0.1)

        # 0.4 away / floor 0.1 = 4 wobbles -> 4 / 6
        assert _compute_drift_score(0.5, 0.9, 0.0) == pytest.approx(0.6667, abs=1e-4)


class TestBaselineFromValues:
    def test_center_is_the_middle_value(self):
        center, _ = _baseline_from_values([0.1, 0.5, 0.9])

        assert center == 0.5

    def test_even_count_uses_the_midpoint(self):
        center, _ = _baseline_from_values([0.2, 0.4, 0.6, 0.8])

        assert center == pytest.approx(0.5)

    def test_wobble_is_the_scaled_median_absolute_deviation(self):
        # distances from the middle value (3) are 2, 1, 0, 1, 2; their
        # middle value is 1, scaled by 1.4826 to be comparable to a std
        _, scale = _baseline_from_values([1, 2, 3, 4, 5])

        assert scale == pytest.approx(1.4826)

    def test_identical_values_have_no_wobble(self):
        assert _baseline_from_values([0.9] * 20) == (0.9, 0.0)

    def test_one_odd_result_barely_moves_the_picture_of_normal(self):
        """Regression (masking): with an average and standard deviation, one
        old 0.10 among results near 0.90 inflated the spread (std ~0.08) and
        made real problems look small for the next 100 predictions."""
        values = [0.90 + 0.001 * (i % 5 - 2) for i in range(99)] + [0.10]

        center, scale = _baseline_from_values(values)

        assert center == pytest.approx(0.90, abs=0.002)
        assert scale < 0.01


class TestRecentConfidences:
    def test_keeps_only_the_most_recent_window(self, setup_database):
        """Regression: the window must be applied before anything is
        computed, otherwise old history leaks into the baseline."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            old_base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(100):
                _seed_prediction(db, model.id, 0.1, old_base + timedelta(minutes=i))
            recent_base = datetime(2026, 6, 1, tzinfo=UTC)
            for i in range(20):
                _seed_prediction(db, model.id, 0.9, recent_base + timedelta(minutes=i))
            current = _seed_prediction(
                db, model.id, 0.5, datetime(2026, 7, 1, tzinfo=UTC)
            )

            values = _recent_confidences(db, current)

            # the 100 newest earlier rows: 20 x 0.9 and 80 x 0.1
            assert len(values) == 100
            assert values.count(0.9) == 20
            assert values.count(0.1) == 80
        finally:
            db.close()

    def test_window_size_can_be_limited(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(30):
                _seed_prediction(db, model.id, i / 100, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, 0.5, base + timedelta(hours=1))

            values = _recent_confidences(db, current, window=5)

            assert values == [0.29, 0.28, 0.27, 0.26, 0.25]
        finally:
            db.close()

    def test_newest_first(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i, conf in enumerate([0.1, 0.2, 0.3, 0.4, 0.5]):
                _seed_prediction(db, model.id, conf, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, 0.9, base + timedelta(hours=1))

            assert _recent_confidences(db, current) == [0.5, 0.4, 0.3, 0.2, 0.1]
        finally:
            db.close()

    def test_excludes_the_current_prediction(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(4):
                _seed_prediction(db, model.id, 0.8, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, 0.1, base + timedelta(hours=1))

            assert _recent_confidences(db, current) == [0.8] * 4
        finally:
            db.close()

    def test_ignores_later_predictions(self, setup_database):
        """Regression: the worker may score a prediction after newer ones
        have been logged; those must not leak into its baseline."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(10):
                _seed_prediction(db, model.id, 0.8, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, 0.1, base + timedelta(hours=1))
            for i in range(10):
                _seed_prediction(
                    db, model.id, 0.2, base + timedelta(hours=2, minutes=i)
                )

            assert _recent_confidences(db, current) == [0.8] * 10
        finally:
            db.close()

    def test_ties_on_timestamp_are_broken_by_id(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            same_time = datetime(2026, 1, 1, tzinfo=UTC)
            _seed_prediction(db, model.id, 0.8, same_time)
            current = _seed_prediction(db, model.id, 0.1, same_time)
            _seed_prediction(db, model.id, 0.2, same_time)

            # only the one with a lower id came "before" the current one
            assert _recent_confidences(db, current) == [0.8]
        finally:
            db.close()

    def test_tied_timestamps_always_come_back_in_the_same_order(self, setup_database):
        """Regression: with identical timestamps the window used to be left
        to the database, so the same prediction could get different windows."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            same_time = datetime(2026, 1, 1, tzinfo=UTC)
            for conf in (0.1, 0.2, 0.3):
                _seed_prediction(db, model.id, conf, same_time)
            current = _seed_prediction(db, model.id, 0.9, same_time)

            first = _recent_confidences(db, current)
            second = _recent_confidences(db, current)

            assert first == second == [0.3, 0.2, 0.1]  # newest id first
        finally:
            db.close()

    def test_skips_predictions_without_a_confidence_score(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            _seed_prediction(db, model.id, 0.9, base)
            _seed_prediction(db, model.id, None, base + timedelta(minutes=1))
            _seed_prediction(db, model.id, 0.7, base + timedelta(minutes=2))
            current = _seed_prediction(db, model.id, 0.5, base + timedelta(hours=1))

            assert _recent_confidences(db, current) == [0.7, 0.9]
        finally:
            db.close()

    def test_other_models_do_not_leak_in(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            other = MLModel(
                name="Other",
                version="1",
                model_type="classification",
                owner_id=model.owner_id,
            )
            db.add(other)
            db.commit()
            db.refresh(other)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            _seed_prediction(db, model.id, 0.8, base)
            _seed_prediction(db, other.id, 0.3, base + timedelta(minutes=1))
            current = _seed_prediction(db, model.id, 0.5, base + timedelta(hours=1))

            assert _recent_confidences(db, current) == [0.8]
        finally:
            db.close()


class TestRunDriftDetection:
    def test_detects_drift_and_creates_alert(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.05)

            base = datetime(2026, 1, 1, tzinfo=UTC)
            baseline = [0.90, 0.91, 0.89, 0.92, 0.88, 0.93, 0.87, 0.94, 0.86, 0.95]
            for i, conf in enumerate(baseline):
                _seed_prediction(db, model.id, conf, base + timedelta(minutes=i))

            current = _seed_prediction(db, model.id, 0.10, base + timedelta(hours=1))

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            assert current.drift_score is not None
            assert current.drift_score > model.drift_threshold

            alert = (
                db.query(Alert)
                .filter(
                    Alert.ml_model_id == model.id,
                    Alert.alert_type == "drift_detected",
                )
                .one_or_none()
            )
            assert alert is not None
            assert alert.triggered_value == current.drift_score
            assert alert.severity == "critical"
        finally:
            db.close()

    def test_no_alert_within_threshold(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.75)

            base = datetime(2026, 1, 1, tzinfo=UTC)
            baseline = [0.90, 0.91, 0.89, 0.92, 0.88, 0.93, 0.87, 0.94, 0.86, 0.95]
            for i, conf in enumerate(baseline):
                _seed_prediction(db, model.id, conf, base + timedelta(minutes=i))

            current = _seed_prediction(db, model.id, 0.89, base + timedelta(hours=1))

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            assert current.drift_score is not None
            assert current.drift_score <= model.drift_threshold
            assert db.query(Alert).count() == 0
        finally:
            db.close()

    def test_skips_when_history_too_short(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)

            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(9):
                _seed_prediction(db, model.id, 0.9, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, 0.1, base + timedelta(hours=1))

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            assert current.drift_score is None
            assert db.query(Alert).count() == 0
        finally:
            db.close()

    def test_skips_when_only_later_predictions_exist(self, setup_database):
        """Regression: a backlogged worker scoring the first prediction
        must not treat predictions logged after it as history."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)

            base = datetime(2026, 1, 1, tzinfo=UTC)
            current = _seed_prediction(db, model.id, 0.9, base)
            for i in range(10):
                _seed_prediction(db, model.id, 0.1, base + timedelta(minutes=i + 1))

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            assert current.drift_score is None
            assert db.query(Alert).count() == 0
        finally:
            db.close()

    def test_skips_prediction_without_confidence(self, setup_database):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)

            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(10):
                _seed_prediction(db, model.id, 0.9, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, None, base + timedelta(hours=1))

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            assert current.drift_score is None
            assert db.query(Alert).count() == 0
        finally:
            db.close()

    @pytest.mark.parametrize("constant", [0.5, 0.9, 0.92, 1.0])
    def test_constant_confidence_baseline_still_catches_a_big_shift(
        self, setup_database, constant
    ):
        """Regression (unreliable when results never vary): a model that always
        gave the same answer has a wobble of exactly 0. The old SQL arithmetic
        then left either exactly 0 (every change scored 0, so no alert) or
        rounding noise of about 1e-8 (every tiny difference scored the maximum),
        depending on the value and the window size. Measured on Postgres, 21 of
        39 such cases were blind. The outcome must not depend on luck."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(20):
                _seed_prediction(db, model.id, constant, base + timedelta(minutes=i))
            current = _seed_prediction(
                db, model.id, constant - 0.4, base + timedelta(hours=1)
            )

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            # 0.4 away with the 0.01 floor is 40 wobbles: 40 / 42, every time
            assert current.drift_score == pytest.approx(0.9524, abs=1e-4)
            assert db.query(Alert).one().severity == "critical"
        finally:
            db.close()

    def test_one_old_outlier_does_not_mute_detection(self, setup_database):
        """Regression (masking): one strange result among normal ones used to
        inflate the spread, so a real drop to 0.70 scored far too low."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(60):
                confidence = 0.10 if i == 10 else 0.90 + 0.001 * (i % 5 - 2)
                _seed_prediction(db, model.id, confidence, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, 0.70, base + timedelta(hours=2))

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            assert current.drift_score > 0.85
            assert db.query(Alert).count() == 1
        finally:
            db.close()

    def test_near_constant_model_ignores_harmless_wobble(self, setup_database):
        """Regression (over-reaction): a model that almost always says 0.95
        has almost no wobble, so a harmless 0.94 used to look extreme and
        raised an alert."""
        db = TestingSessionLocal()
        try:
            model = _seed_model(db, drift_threshold=0.5)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            history = [0.95] * 18 + [0.94, 0.96]
            for i, confidence in enumerate(history):
                _seed_prediction(db, model.id, confidence, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, 0.94, base + timedelta(hours=1))

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            assert current.drift_score < 0.5
            assert db.query(Alert).count() == 0
        finally:
            db.close()

    def test_scores_once_there_are_exactly_ten_earlier_predictions(
        self, setup_database
    ):
        db = TestingSessionLocal()
        try:
            model = _seed_model(db)
            base = datetime(2026, 1, 1, tzinfo=UTC)
            for i in range(10):
                _seed_prediction(db, model.id, 0.9, base + timedelta(minutes=i))
            current = _seed_prediction(db, model.id, 0.9, base + timedelta(hours=1))

            run_drift_detection(db, prediction_id=current.id, model_id=model.id)

            db.refresh(current)
            assert current.drift_score == 0.0  # scored, and perfectly typical
        finally:
            db.close()

    def test_errors_propagate_for_celery_retry(self):
        """Failures must bubble up so the Celery task can retry."""
        db = MagicMock()
        db.query.side_effect = RuntimeError("db down")

        with pytest.raises(RuntimeError, match="db down"):
            run_drift_detection(db, prediction_id=1, model_id=1)

        db.rollback.assert_called_once()
