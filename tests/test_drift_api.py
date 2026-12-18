"""The drift endpoints: who may call them, what they return, their limits."""

import random
from datetime import UTC, datetime, timedelta

import pytest

from app.models.prediction import Prediction
from tests.conftest import TestingSessionLocal

BASE = datetime(2026, 1, 1, tzinfo=UTC)


def _seed(model_id: int, n: int, mean: float = 65.0, seed: int = 1, start: int = 0):
    rng = random.Random(seed)
    db = TestingSessionLocal()
    try:
        db.add_all(
            Prediction(
                ml_model_id=model_id,
                input_data={
                    "monthly_charge": rng.gauss(mean, 10),
                    "plan": "pro" if rng.random() < 0.3 else "basic",
                },
                prediction_output={"label": "x"},
                confidence_score=0.9,
                created_at=BASE + timedelta(seconds=start + i),
            )
            for i in range(n)
        )
        db.commit()
    finally:
        db.close()


@pytest.fixture
def drifting_model(client, auth_headers, registered_model):
    """300 normal predictions, then 300 drifted ones, checked once."""
    mid = registered_model["id"]
    _seed(mid, 300, mean=65, seed=1)
    _seed(mid, 300, mean=90, seed=2, start=1000)
    response = client.post(f"/models/{mid}/drift/check", headers=auth_headers)
    assert response.status_code == 200, response.text
    return mid


class TestReadingTheState:
    def test_a_new_model_is_collecting_a_baseline(
        self, client, auth_headers, registered_model
    ):
        mid = registered_model["id"]
        _seed(mid, 120)

        body = client.get(f"/models/{mid}/drift/", headers=auth_headers).json()

        assert body["state"] == "collecting_baseline"
        assert (body["predictions_have"], body["predictions_need"]) == (120, 300)
        assert body["reference"] is None and body["latest_report"] is None

    def test_after_a_check_the_state_carries_the_report(
        self, client, auth_headers, drifting_model
    ):
        body = client.get(
            f"/models/{drifting_model}/drift/", headers=auth_headers
        ).json()

        assert body["state"] == "monitoring"
        assert body["reference"]["source"] == "auto"
        assert body["reference"]["sample_size"] == 300
        report = body["latest_report"]
        assert report["status"] == "drift"
        assert report["worst_feature"] == "monthly_charge"
        assert report["alert_eligible"] is True
        feature = report["features"]["monthly_charge"]
        assert feature["kind"] == "numeric" and feature["status"] == "drift"
        assert report["features"]["plan"]["kind"] == "categorical"

    def test_the_alert_appears_in_the_alerts_api(
        self, client, auth_headers, drifting_model
    ):
        alerts = client.get(
            f"/models/{drifting_model}/alerts/?alert_type=input_drift",
            headers=auth_headers,
        ).json()["items"]
        assert len(alerts) == 1
        assert alerts[0]["is_resolved"] is False
        assert alerts[0]["occurrence_count"] == 1


class TestRunningACheck:
    def test_checking_again_with_nothing_new_adds_no_report(
        self, client, auth_headers, drifting_model
    ):
        client.post(f"/models/{drifting_model}/drift/check", headers=auth_headers)

        reports = client.get(
            f"/models/{drifting_model}/drift/reports", headers=auth_headers
        ).json()

        assert reports["total"] == 1
        assert reports["items"][0]["status"] == "drift"
        assert "features" not in reports["items"][0]  # the list stays light

    def test_a_check_is_rate_limited(
        self, client, auth_headers, registered_model, enable_rate_limiting
    ):
        url = f"/models/{registered_model['id']}/drift/check"
        codes = [client.post(url, headers=auth_headers).status_code for _ in range(6)]
        assert codes == [200] * 5 + [429]


class TestRepinning:
    def test_repin_with_no_body_uses_the_default_size(
        self, client, auth_headers, drifting_model
    ):
        response = client.post(
            f"/models/{drifting_model}/drift/reference", headers=auth_headers
        )
        assert response.status_code == 201
        assert response.json()["source"] == "manual"
        assert response.json()["sample_size"] == 300
        assert response.json()["is_active"] is True

    def test_repin_resolves_the_open_alert(self, client, auth_headers, drifting_model):
        client.post(
            f"/models/{drifting_model}/drift/reference",
            json={"sample_size": 200},
            headers=auth_headers,
        )
        alerts = client.get(
            f"/models/{drifting_model}/alerts/?alert_type=input_drift",
            headers=auth_headers,
        ).json()["items"]
        assert [a["is_resolved"] for a in alerts] == [True]

    def test_repin_needs_enough_predictions(
        self, client, auth_headers, registered_model
    ):
        mid = registered_model["id"]
        _seed(mid, 250)
        response = client.post(
            f"/models/{mid}/drift/reference",
            json={"sample_size": 300},
            headers=auth_headers,
        )
        assert response.status_code == 422
        assert "250" in response.json()["detail"]

    @pytest.mark.parametrize("size", [199, 2001, 0, -5])
    def test_repin_size_is_bounded(self, client, auth_headers, registered_model, size):
        response = client.post(
            f"/models/{registered_model['id']}/drift/reference",
            json={"sample_size": size},
            headers=auth_headers,
        )
        assert response.status_code == 422


class TestInputValidation:
    @pytest.mark.parametrize("query", ["limit=0", "limit=101", "skip=-1"])
    def test_report_paging_is_bounded(
        self, client, auth_headers, registered_model, query
    ):
        response = client.get(
            f"/models/{registered_model['id']}/drift/reports?{query}",
            headers=auth_headers,
        )
        assert response.status_code == 422

    def test_paging_walks_through_reports(self, client, auth_headers, registered_model):
        mid = registered_model["id"]
        _seed(mid, 300, seed=1)
        for step in range(3):
            _seed(mid, 100, mean=90, seed=10 + step, start=1000 + step * 200)
            client.post(f"/models/{mid}/drift/check", headers=auth_headers)

        page1 = client.get(
            f"/models/{mid}/drift/reports?limit=2", headers=auth_headers
        ).json()
        page2 = client.get(
            f"/models/{mid}/drift/reports?limit=2&skip=2", headers=auth_headers
        ).json()

        assert page1["total"] == 3
        assert len(page1["items"]) == 2 and len(page2["items"]) == 1
        ids = [r["id"] for r in page1["items"] + page2["items"]]
        assert ids == sorted(ids, reverse=True)  # newest first


class TestAccess:
    URLS = [
        ("get", "/models/{m}/drift/"),
        ("get", "/models/{m}/drift/reports"),
        ("post", "/models/{m}/drift/reference"),
        ("post", "/models/{m}/drift/check"),
    ]

    @pytest.mark.parametrize("method,path", URLS)
    def test_no_token_is_401(self, client, registered_model, method, path):
        url = path.format(m=registered_model["id"])
        assert getattr(client, method)(url).status_code == 401

    def test_unknown_model_is_404(self, client, auth_headers):
        assert (
            client.get("/models/99999/drift/", headers=auth_headers).status_code == 404
        )

    def test_a_read_only_client_can_read_but_not_change(
        self, client, registered_model, client_token
    ):
        headers = client_token(["models:read"])
        mid = registered_model["id"]
        assert client.get(f"/models/{mid}/drift/", headers=headers).status_code == 200
        assert (
            client.get(f"/models/{mid}/drift/reports", headers=headers).status_code
            == 200
        )
        for path in ("reference", "check"):
            response = client.post(f"/models/{mid}/drift/{path}", headers=headers)
            assert response.status_code == 403

    def test_a_client_without_model_scopes_is_refused(
        self, client, registered_model, client_token
    ):
        headers = client_token(["predictions:write"])
        url = f"/models/{registered_model['id']}/drift/"
        assert client.get(url, headers=headers).status_code == 403
