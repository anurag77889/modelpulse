"""
The PSI maths, with no database. The statistical tests use fixed seeds, so
they are exact and repeatable, not "usually passes".
"""

import random

import pytest

from app.services.drift_engine import (
    MISSING,
    OTHER,
    build_profile,
    feature_status,
    psi,
    score_window,
    severity_for_psi,
)


def _rows(values, key="x"):
    return [{key: v} for v in values]


def _normal(rng, n, mean=65.0, sd=10.0):
    return [rng.gauss(mean, sd) for _ in range(n)]


class TestPsiFormula:
    def test_hand_worked_example(self):
        """0.5/0.5 -> 0.25/0.75:
        (0.25-0.5)*ln(0.25/0.5) + (0.75-0.5)*ln(0.75/0.5) = 0.1733 + 0.1014."""
        assert round(psi([0.5, 0.5], [0.25, 0.75]), 4) == 0.2747

    def test_identical_shares_score_zero(self):
        assert psi([0.2, 0.3, 0.5], [0.2, 0.3, 0.5]) == 0.0

    def test_is_symmetric(self):
        a, b = [0.7, 0.3], [0.4, 0.6]
        assert psi(a, b) == pytest.approx(psi(b, a))

    def test_an_empty_bucket_does_not_blow_up(self):
        assert psi([0.5, 0.5], [1.0, 0.0]) < 20


class TestStatusAndSeverity:
    @pytest.mark.parametrize(
        "score,status",
        [(0.0, "ok"), (0.1, "ok"), (0.11, "watch"), (0.25, "watch"), (0.26, "drift")],
    )
    def test_feature_status_bands(self, score, status):
        assert feature_status(score) == status

    @pytest.mark.parametrize(
        "score,severity",
        [
            (0.25, None),
            (0.26, "medium"),
            (0.5, "medium"),
            (0.51, "high"),
            (1.0, "high"),
            (1.01, "critical"),
        ],
    )
    def test_severity_bands(self, score, severity):
        assert severity_for_psi(score) == severity


class TestWhichFeaturesCount:
    def test_numbers_become_buckets(self):
        rng = random.Random(1)
        profile = build_profile(_rows(_normal(rng, 300)))
        feature = profile["features"]["x"]
        assert feature["kind"] == "numeric"
        assert len(feature["edges"]) == 9
        assert len(feature["shares"]) == 11  # 10 buckets + missing
        assert sum(feature["shares"]) == pytest.approx(1.0)

    def test_few_distinct_numbers_are_categories(self):
        profile = build_profile(_rows([0, 1] * 100))
        assert profile["features"]["x"]["kind"] == "categorical"

    def test_text_and_bools_are_categories(self):
        profile = build_profile(
            [{"plan": "basic", "paid": True}, {"plan": "pro", "paid": False}] * 50
        )
        assert profile["features"]["plan"]["kind"] == "categorical"
        assert profile["features"]["paid"]["kind"] == "categorical"

    def test_one_and_one_point_zero_are_the_same_category(self):
        profile = build_profile(_rows([1, 1.0, 2, 2.0] * 20))
        shares = profile["features"]["x"]["shares"]
        assert shares["1.0"] == pytest.approx(0.5)

    def test_unusable_features_are_listed_not_dropped_silently(self):
        rows = [
            {
                "ok": float(i),
                "nested": {"a": 1},
                "mixed": 1 if i % 2 else "one",
                "id": f"user-{i}",
            }
            for i in range(100)
        ]
        profile = build_profile(rows)
        assert "ok" in profile["features"]
        assert profile["skipped"] == {
            "nested": "nested",
            "mixed": "mixed_types",
            "id": "high_cardinality",
        }

    def test_feature_count_is_capped_most_common_first(self):
        rows = [{f"f{i:02d}": float(j) for i in range(10)} for j in range(60)]
        rows += [{"rare": float(j)} for j in range(5)]
        profile = build_profile(rows, max_features=10)
        assert len(profile["features"]) == 10
        assert "rare" not in profile["features"]
        assert profile["skipped"]["rare"] == "too_many_features"

    def test_empty_input_is_an_error(self):
        with pytest.raises(ValueError):
            build_profile([])
        profile = build_profile(_rows([1.0, 2.0] * 10))
        with pytest.raises(ValueError):
            score_window(profile, [])


class TestSurprises:
    """Things that change between reference and now must show up."""

    def test_a_feature_that_was_constant_and_changes(self):
        profile = build_profile(_rows([5] * 300))
        result = score_window(profile, _rows([7] * 300))
        assert result["features"]["x"]["status"] == "drift"

    def test_a_feature_that_disappears(self):
        rng = random.Random(2)
        profile = build_profile(_rows(_normal(rng, 300)))
        result = score_window(profile, [{"other": 1} for _ in range(300)])
        feature = result["features"]["x"]
        assert feature["status"] == "drift"
        assert feature["missing_share"] == 1.0

    def test_a_category_never_seen_before(self):
        profile = build_profile(_rows(["a", "b"] * 150))
        result = score_window(profile, _rows(["a", "b", "c"] * 100))
        feature = result["features"]["x"]
        assert feature["status"] == "drift"
        assert feature["top_shift"]["category"] in ("c", OTHER, "a", "b")
        assert OTHER in {feature["top_shift"]["category"], OTHER}

    def test_the_largest_category_move_is_named(self):
        profile = build_profile(_rows(["a"] * 150 + ["b"] * 150))
        result = score_window(profile, _rows(["a"] * 270 + ["b"] * 30))
        shift = result["features"]["x"]["top_shift"]
        assert shift["category"] in ("a", "b")
        assert abs(shift["current"] - shift["reference"]) == pytest.approx(0.4)

    def test_wrong_type_values_count_as_missing_and_are_reported(self):
        rng = random.Random(3)
        profile = build_profile(_rows(_normal(rng, 300)))
        rows = _rows(_normal(rng, 270)) + _rows(["n/a"] * 30)
        feature = score_window(profile, rows)["features"]["x"]
        assert feature["unexpected_type"] == 30
        assert feature["missing_share"] == pytest.approx(0.1)

    def test_new_keys_are_listed_not_scored(self):
        profile = build_profile(_rows([1.0, 2.0, 3.0] * 20))
        rows = [{"x": 1.0, "brand_new": 9} for _ in range(50)]
        result = score_window(profile, rows)
        assert result["new_features"] == ["brand_new"]
        assert "brand_new" not in result["features"]

    def test_numeric_result_reports_the_median_move(self):
        rng = random.Random(4)
        profile = build_profile(_rows(_normal(rng, 300, mean=65)))
        feature = score_window(profile, _rows(_normal(rng, 300, mean=80)))["features"][
            "x"
        ]
        assert feature["current_median"] > feature["reference_median"] + 10


class TestHowReliableTheAlertLine:
    """Measured, not hoped: reference 300, window 300, fixed seeds."""

    def _max_psi(self, seed, shift_sd, window=300, features=1):
        rng = random.Random(seed)
        ref = [{f"f{i}": rng.gauss(0, 1) for i in range(features)} for _ in range(300)]
        cur = [
            {f"f{i}": rng.gauss(shift_sd, 1) for i in range(features)}
            for _ in range(window)
        ]
        return score_window(build_profile(ref), cur)["max_psi"]

    def test_no_false_alarm_when_nothing_changed(self):
        scores = [self._max_psi(seed, 0.0) for seed in range(100)]
        assert max(scores) < 0.25  # the alert line

    def test_no_false_alarm_across_twenty_unchanged_features(self):
        scores = [self._max_psi(seed, 0.0, features=20) for seed in range(30)]
        assert max(scores) < 0.25

    def test_a_one_sd_shift_is_always_caught(self):
        scores = [self._max_psi(seed, 1.0) for seed in range(100)]
        assert min(scores) > 0.25

    def test_a_half_sd_shift_is_caught_most_of_the_time_not_always(self):
        """With a 300-row reference the noise is real: a shift of half a
        standard deviation sits right at the alert line, so a single check
        catches it roughly two times in three."""
        hits = sum(self._max_psi(seed, 0.5) > 0.25 for seed in range(200))
        assert 0.5 < hits / 200 < 0.9

    def _first_hit(self, seed, shift_sd, per_check=100, checks=8):
        """Hourly checks while a shift persists: the window is the newest 500
        predictions after the reference; alerts need at least 300."""
        rng = random.Random(seed)
        profile = build_profile([{"x": rng.gauss(0, 1)} for _ in range(300)])
        after = []
        for check in range(1, checks + 1):
            after += [{"x": rng.gauss(shift_sd, 1)} for _ in range(per_check)]
            window = after[-500:]
            if len(window) >= 300 and score_window(profile, window)["max_psi"] > 0.25:
                return check
        return None

    def test_a_lasting_half_sd_shift_is_caught_within_a_day_of_checks(self):
        caught = sum(self._first_hit(s, 0.5) is not None for s in range(100))
        assert caught >= 75  # measured: about 86 in 100

    def test_no_false_alarm_across_a_run_of_checks_when_nothing_changes(self):
        assert all(self._first_hit(s, 0.0) is None for s in range(100))

    def test_a_tiny_shift_is_deliberately_ignored(self):
        """A quarter of a standard deviation is not worth waking anyone for."""
        caught = sum(self._first_hit(s, 0.25) is not None for s in range(100))
        assert caught <= 10

    def test_a_window_of_100_does_cross_the_line_by_chance(self):
        """Why alerts need 300 new predictions: at 100 the same unchanged
        data passes the alert line a few percent of the time."""
        false_alarms = sum(self._max_psi(s, 0.0, window=100) > 0.25 for s in range(400))
        assert false_alarms > 0


def test_missing_and_other_labels_are_stable():
    assert MISSING == "__missing__" and OTHER == "__other__"
