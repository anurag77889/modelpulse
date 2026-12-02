import pytest
from fastapi.testclient import TestClient

from tests.test_ownership import ROUTES

PROTECTED = ROUTES + [
    ("GET", "/auth/me", None),
    ("GET", "/oauth/clients", None),
    ("POST", "/oauth/clients", {"name": "x", "scopes": ["models:read"]}),
    ("POST", "/oauth/clients/mpc_x/rotate-secret", None),
    ("DELETE", "/oauth/clients/mpc_x", None),
]


def _path(template: str) -> str:
    return template.format(m=1)


@pytest.mark.parametrize(
    "method,path,body", PROTECTED, ids=[f"{m} {p}" for m, p, _ in PROTECTED]
)
def test_missing_token_is_401_with_challenge(
    client: TestClient, method: str, path: str, body: dict | None
):
    """No credentials is an authentication failure (401), not a permission
    failure (403), and must tell the client how to authenticate."""
    response = client.request(method, _path(path), json=body)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {"detail": "Could not validate credentials"}


@pytest.mark.parametrize(
    "header",
    ["Basic dXNlcjpwYXNz", "token abc", "Bearer", "Bearer ", "justtext", ""],
)
def test_malformed_authorization_header_is_401(client: TestClient, header: str):
    response = client.get("/auth/me", headers={"Authorization": header})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_permission_failures_stay_403(client: TestClient, client_token):
    """Authenticated but not allowed is still 403: a client token on a
    user-only route, and a token missing the scope a route needs."""
    headers = client_token(["models:read"])

    assert client.get("/oauth/clients", headers=headers).status_code == 403
    assert client.delete("/models/1", headers=headers).status_code == 403
