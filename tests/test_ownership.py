import pytest
from fastapi.testclient import TestClient

NOT_FOUND = {"detail": "Resource not found"}

# Every route that takes a {model_id}, with a body valid enough to get past
# request validation so the ownership check is what decides the response.
ROUTES = [
    ("GET", "/models/{m}", None),
    ("PATCH", "/models/{m}", {"description": "hijack"}),
    ("DELETE", "/models/{m}", None),
    ("GET", "/models/{m}/summary", None),
    (
        "POST",
        "/models/{m}/predictions/",
        {"input_data": {"a": 1}, "prediction_output": {"l": "x"}},
    ),
    ("GET", "/models/{m}/predictions/", None),
    ("GET", "/models/{m}/predictions/stats", None),
    ("GET", "/models/{m}/predictions/1", None),
    ("PATCH", "/models/{m}/predictions/1/label", {"actual_output": {"l": "x"}}),
    ("GET", "/models/{m}/drift/", None),
    ("GET", "/models/{m}/drift/reports", None),
    ("POST", "/models/{m}/drift/reference", {"sample_size": 300}),
    ("POST", "/models/{m}/drift/check", None),
    ("GET", "/models/{m}/alerts/", None),
    ("GET", "/models/{m}/alerts/stats", None),
    ("GET", "/models/{m}/alerts/1", None),
    ("PATCH", "/models/{m}/alerts/1/resolve", None),
    ("PATCH", "/models/{m}/alerts/resolve-all", None),
]


@pytest.fixture
def other_user_headers(client: TestClient, registered_user: dict) -> dict:
    client.post(
        "/auth/register",
        json={
            "email": "intruder@example.com",
            "username": "intruder",
            "password": "intruderpassword1",
        },
    )
    login = client.post(
        "/auth/login",
        json={"email": "intruder@example.com", "password": "intruderpassword1"},
    )
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.parametrize(
    "method,path,body", ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES]
)
def test_other_users_model_is_indistinguishable_from_a_missing_one(
    client: TestClient,
    registered_model: dict,
    other_user_headers: dict,
    method: str,
    path: str,
    body: dict | None,
):
    """Cross-user access must answer exactly like a model that doesn't exist,
    so a caller can't tell which ids are taken."""
    others = client.request(
        method,
        path.format(m=registered_model["id"]),
        headers=other_user_headers,
        json=body,
    )
    missing = client.request(
        method, path.format(m=999999), headers=other_user_headers, json=body
    )

    assert others.status_code == 404
    assert others.json() == NOT_FOUND
    assert (others.status_code, others.json()) == (
        missing.status_code,
        missing.json(),
    )


def test_owner_is_unaffected(client: TestClient, auth_headers: dict, registered_model):
    response = client.get(f"/models/{registered_model['id']}", headers=auth_headers)
    assert response.status_code == 200
