from datetime import UTC, datetime

from fastapi.testclient import TestClient

from app.core.redis import redis_client
from app.models.alert import Alert
from app.utils.cache import model_summary_cache_key
from tests.conftest import TestingSessionLocal


def _seed_alert(
    model_id: int, alert_type: str, severity: str, resolved: bool = False
) -> None:
    """Directly insert an alert into the test DB — bypasses background tasks.

    A model can have only one OPEN alert of each type, so a test that needs
    several of the same type seeds the older ones as resolved history."""
    db = TestingSessionLocal()
    try:
        alert = Alert(
            alert_type=alert_type,
            message=f"Test {alert_type} alert",
            severity=severity,
            triggered_value=0.8,
            ml_model_id=model_id,
            is_resolved=resolved,
            resolved_at=datetime.now(UTC) if resolved else None,
        )
        db.add(alert)
        db.commit()
    finally:
        db.close()


class TestListAlerts:
    def test_list_alerts_empty(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        response = client.get(
            f"/models/{model_id}/alerts/",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 0

    def test_list_alerts_with_data(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high")
        _seed_alert(model_id, "low_confidence", "medium")

        response = client.get(
            f"/models/{model_id}/alerts/",
            headers=auth_headers,
        )
        body = response.json()
        assert body["total"] == 2

    def test_list_alerts_without_token(
        self, client: TestClient, registered_model: dict
    ):
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high")
        _seed_alert(model_id, "low_confidence", "medium")

        response = client.get(
            f"/models/{model_id}/alerts/",
        )
        assert response.status_code == 401

    def test_filter_by_severity(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high")
        _seed_alert(model_id, "low_confidence", "medium")

        response = client.get(
            f"/models/{model_id}/alerts/?severity=high",
            headers=auth_headers,
        )
        body = response.json()
        assert body["total"] == 1
        assert body["items"][0]["severity"] == "high"

    def test_filter_unresolved(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high")

        response = client.get(
            f"/models/{model_id}/alerts/?is_resolved=false",
            headers=auth_headers,
        )
        body = response.json()
        assert body["total"] == 1


class TestResolveAlert:
    def test_resolve_alert_success(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high")

        # Get the alert ID
        alerts = client.get(
            f"/models/{model_id}/alerts/",
            headers=auth_headers,
        )
        alert_id = alerts.json()["items"][0]["id"]

        response = client.patch(
            f"/models/{model_id}/alerts/{alert_id}/resolve",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["is_resolved"] is True
        assert body["resolved_at"] is not None

    def test_resolve_alert_without_token(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high")

        # Get the alert ID
        alerts = client.get(f"/models/{model_id}/alerts/", headers=auth_headers)
        alert_id = alerts.json()["items"][0]["id"]

        response = client.patch(
            f"/models/{model_id}/alerts/{alert_id}/resolve",
        )

        assert response.status_code == 401

    def test_resolve_alert_not_found(
        self, client: TestClient, registered_model: dict, auth_headers: dict
    ):
        model_id = registered_model["id"]
        alert_id = 9999999

        response = client.patch(
            f"/models/{model_id}/alerts/{alert_id}/resolve",
            headers=auth_headers,
        )

        assert response.status_code == 404

    def test_resolve_other_users_alert_returns_404(
        self, client: TestClient, registered_model: dict, auth_headers: dict
    ):
        # Second user tries to label first user's prediction
        client.post(
            "/auth/register",
            json={
                "email": "attacker@example.com",
                "username": "attacker",
                "password": "password123",
            },
        )
        login = client.post(
            "/auth/login",
            json={
                "email": "attacker@example.com",
                "password": "password123",
            },
        )
        attacker_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high")

        # Get the alert ID
        alerts = client.get(f"/models/{model_id}/alerts/", headers=auth_headers)
        alert_id = alerts.json()["items"][0]["id"]

        response = client.patch(
            f"/models/{model_id}/alerts/{alert_id}/resolve",
            headers=attacker_headers,
        )
        assert response.status_code == 404

    def test_resolve_alert_idempotent(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high")

        alerts = client.get(f"/models/{model_id}/alerts/", headers=auth_headers)
        alert_id = alerts.json()["items"][0]["id"]

        # Resolve twice — both should succeed
        r1 = client.patch(
            f"/models/{model_id}/alerts/{alert_id}/resolve",
            headers=auth_headers,
        )
        r2 = client.patch(
            f"/models/{model_id}/alerts/{alert_id}/resolve",
            headers=auth_headers,
        )
        assert r1.status_code == 200
        assert r2.status_code == 200

    def test_resolve_alert_invalidates_summary_cache(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        cache_key = model_summary_cache_key(model_id)

        _seed_alert(model_id, "drift_detected", "high")

        # Populate cache
        response = client.get(
            f"/models/{model_id}/summary",
            headers=auth_headers,
        )

        assert response.status_code == 200
        assert redis_client.exists(cache_key) == 1

        # Verify initial unresolved alerts
        assert response.json()["unresolved_alerts"] == 1

        # Get alert ID
        alerts = client.get(
            f"/models/{model_id}/alerts/",
            headers=auth_headers,
        )
        alert_id = alerts.json()["items"][0]["id"]

        # Resolve alert
        response = client.patch(
            f"/models/{model_id}/alerts/{alert_id}/resolve",
            headers=auth_headers,
        )

        assert response.status_code == 200

        # Cache should be invalidated
        assert redis_client.exists(cache_key) == 0

        # Cache should be rebuilt with updated statistics
        response = client.get(
            f"/models/{model_id}/summary",
            headers=auth_headers,
        )

        assert response.status_code == 200
        body = response.json()

        assert body["unresolved_alerts"] == 0
        assert redis_client.exists(cache_key) == 1


class TestBulkResolve:
    def test_bulk_resolve_all(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        cache_key = model_summary_cache_key(model_id)

        _seed_alert(model_id, "drift_detected", "high")
        _seed_alert(model_id, "low_confidence", "medium")
        _seed_alert(model_id, "high_latency", "critical")

        # Populate cache before bulk resolving
        response = client.get(
            f"/models/{model_id}/summary",
            headers=auth_headers,
        )
        assert response.status_code == 200
        assert redis_client.exists(cache_key) == 1

        response = client.patch(
            f"/models/{model_id}/alerts/resolve-all",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["resolved_count"] == 3

        # Bulk resolve must invalidate the cached summary too
        assert redis_client.exists(cache_key) == 0

        # Confirm all resolved
        alerts = client.get(
            f"/models/{model_id}/alerts/?is_resolved=true",
            headers=auth_headers,
        )
        assert alerts.json()["total"] == 3


class TestAlertStats:
    def test_alert_stats(
        self,
        client: TestClient,
        registered_model: dict,
        auth_headers: dict,
    ):
        model_id = registered_model["id"]
        _seed_alert(model_id, "drift_detected", "high", resolved=True)
        _seed_alert(model_id, "drift_detected", "critical")
        _seed_alert(model_id, "low_confidence", "medium")

        response = client.get(
            f"/models/{model_id}/alerts/stats",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["total_alerts"] == 3
        assert body["unresolved_alerts"] == 2
        assert body["resolved_alerts"] == 1
        assert body["by_severity"]["high"] == 1
        assert body["by_severity"]["critical"] == 1
        assert body["by_type"]["drift_detected"] == 2
        assert body["by_type"]["low_confidence"] == 1

    def test_alert_stats_empty(
        self, client: TestClient, registered_model: dict, auth_headers: dict
    ):
        model_id = registered_model["id"]

        response = client.get(f"/models/{model_id}/alerts/stats", headers=auth_headers)
        body = response.json()
        assert response.status_code == 200
        assert body["total_alerts"] == 0
