from datetime import timedelta

from fastapi.testclient import TestClient

from app.core.security import create_access_token


class TestRegister:
    def test_register_success(self, client: TestClient):
        response = client.post(
            "/auth/register",
            json={
                "email": "new@example.com",
                "username": "newuser",
                "password": "securepassword",
            },
        )
        assert response.status_code == 201
        body = response.json()
        assert body["email"] == "new@example.com"
        assert body["username"] == "newuser"
        assert "password" not in body
        assert "hashed_password" not in body

    def test_register_duplicate_email(self, client: TestClient, registered_user: dict):
        response = client.post(
            "/auth/register",
            json={
                "email": "test@example.com",  # same email as registered_user
                "username": "different",
                "password": "password123",
            },
        )
        assert response.status_code == 409

    def test_register_duplicate_username(
        self, client: TestClient, registered_user: dict
    ):
        response = client.post(
            "/auth/register",
            json={
                "email": "different@example.com",
                "username": "testuser",  # same username as registered_user
                "password": "password123",
            },
        )
        assert response.status_code == 409

    def test_register_invalid_email(self, client: TestClient):
        response = client.post(
            "/auth/register",
            json={
                "email": "not-an-email",
                "username": "someuser",
                "password": "password123",
            },
        )
        assert response.status_code == 422

    def test_register_short_password(self, client: TestClient):
        response = client.post(
            "/auth/register",
            json={
                "email": "user@example.com",
                "username": "someuser",
                "password": "short",  # less than 8 chars
            },
        )
        assert response.status_code == 422

    def test_register_missing_fields(self, client: TestClient):
        response = client.post("/auth/register", json={})
        assert response.status_code == 422


class TestLogin:
    def test_login_success(self, client: TestClient, registered_user: dict):
        response = client.post(
            "/auth/login",
            json={
                "email": "test@example.com",
                "password": "testpassword123",
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert isinstance(body["access_token"], str)
        assert body["access_token"] != ""
        assert body["token_type"] == "bearer"

    def test_login_wrong_password(self, client: TestClient, registered_user: dict):
        response = client.post(
            "/auth/login",
            json={
                "email": "test@example.com",
                "password": "wrongpassword",
            },
        )
        assert response.status_code == 401

    def test_login_nonexistent_email(self, client: TestClient):
        response = client.post(
            "/auth/login",
            json={
                "email": "ghost@example.com",
                "password": "password123",
            },
        )
        assert response.status_code == 401

    def test_login_returns_no_password(self, client: TestClient, registered_user: dict):
        response = client.post(
            "/auth/login",
            json={
                "email": "test@example.com",
                "password": "testpassword123",
            },
        )
        body = response.json()
        assert "password" not in body
        assert "hashed_password" not in body

    def test_login_empty_fields(self, client: TestClient, registered_user: dict):
        response = client.post(
            "/auth/login",
            json={
                "email": "",
                "password": "",
            },
        )
        body = response.json()

        assert "detail" in body
        assert response.status_code == 422

    def test_login_empty_body(self, client: TestClient, registered_user: dict):
        response = client.post("/auth/login", json={})
        assert response.status_code == 422


class TestGetMe:
    def test_get_me_success(self, client: TestClient, auth_headers: dict):
        response = client.get("/auth/me", headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["email"] == "test@example.com"
        assert body["username"] == "testuser"

    def test_get_me_no_token(self, client: TestClient):
        response = client.get("/auth/me")
        assert response.status_code == 401

    def test_get_me_invalid_token(self, client: TestClient):
        response = client.get(
            "/auth/me", headers={"Authorization": "Bearer invalidtoken"}
        )
        assert response.status_code == 401

    def test_get_me_invalid_authorization_header(self, client: TestClient):
        response = client.get("/auth/me", headers={"Authorization": "invalidtoken"})
        assert response.status_code == 401

    def test_get_me_expired_token(self, client: TestClient, registered_user: dict):

        expired_token = create_access_token(
            subject=registered_user["id"], expires_delta=timedelta(minutes=-1)
        )

        response = client.get(
            "/auth/me", headers={"Authorization": f"Bearer {expired_token}"}
        )

        assert response.status_code == 401


class TestLoginTiming:
    """A login for an unknown email must cost the same bcrypt work as a
    login with a wrong password, or response time reveals which emails
    have accounts."""

    def test_unknown_email_still_runs_bcrypt(self, client: TestClient):
        from unittest.mock import patch

        from app.services.auth_service import _DUMMY_HASH

        with patch(
            "app.services.auth_service.verify_password", return_value=False
        ) as verify:
            response = client.post(
                "/auth/login",
                json={"email": "ghost@example.com", "password": "password123"},
            )

        assert response.status_code == 401
        verify.assert_called_once_with("password123", _DUMMY_HASH)

    def test_known_email_wrong_password_runs_bcrypt_once(
        self, client: TestClient, registered_user: dict
    ):
        from unittest.mock import patch

        with patch(
            "app.services.auth_service.verify_password", return_value=False
        ) as verify:
            response = client.post(
                "/auth/login",
                json={"email": "test@example.com", "password": "wrongpassword"},
            )

        assert response.status_code == 401
        assert verify.call_count == 1

    def test_unknown_and_wrong_password_look_identical(
        self, client: TestClient, registered_user: dict
    ):
        unknown = client.post(
            "/auth/login",
            json={"email": "ghost@example.com", "password": "password123"},
        )
        wrong = client.post(
            "/auth/login",
            json={"email": "test@example.com", "password": "wrongpassword"},
        )
        assert unknown.status_code == wrong.status_code == 401
        assert unknown.json() == wrong.json()

    def test_dummy_hash_uses_the_same_cost_as_real_hashes(
        self, client: TestClient, registered_user: dict
    ):
        from app.models.user import User
        from app.services.auth_service import _DUMMY_HASH
        from tests.conftest import TestingSessionLocal

        db = TestingSessionLocal()
        try:
            real_hash = db.query(User).one().hashed_password
        finally:
            db.close()

        # "$2b$12$..." -> same bcrypt version and cost factor
        assert _DUMMY_HASH[:7] == real_hash[:7]


class TestRegisterRace:
    """Two registrations can both pass the duplicate checks; the database's
    unique constraints must then produce a 409, not a 500."""

    def _register(self, client: TestClient, email: str, username: str):
        from unittest.mock import patch

        # Simulate losing the race: the pre-checks see nothing, even though
        # the user was created by the other request in the meantime.
        with (
            patch("app.services.auth_service.get_user_by_email", return_value=None),
            patch("app.services.auth_service.get_user_by_username", return_value=None),
        ):
            return client.post(
                "/auth/register",
                json={"email": email, "username": username, "password": "password123"},
            )

    def test_duplicate_email_after_passing_checks_is_409(
        self, client: TestClient, registered_user: dict
    ):
        response = self._register(client, "test@example.com", "brandnewname")
        assert response.status_code == 409

    def test_duplicate_username_after_passing_checks_is_409(
        self, client: TestClient, registered_user: dict
    ):
        response = self._register(client, "brandnew@example.com", "testuser")
        assert response.status_code == 409

    def test_failed_registration_leaves_session_usable(
        self, client: TestClient, registered_user: dict
    ):
        """The rollback must leave the connection healthy for later requests."""
        self._register(client, "test@example.com", "brandnewname")

        response = client.post(
            "/auth/register",
            json={
                "email": "fresh@example.com",
                "username": "freshuser",
                "password": "password123",
            },
        )
        assert response.status_code == 201


class TestPasswordLength:
    """bcrypt reads only the first 72 bytes, so longer passwords are refused
    at registration instead of being silently truncated."""

    def _register(self, client: TestClient, password: str):
        return client.post(
            "/auth/register",
            json={
                "email": "length@example.com",
                "username": "lengthuser",
                "password": password,
            },
        )

    def test_72_bytes_is_accepted(self, client: TestClient):
        assert self._register(client, "a" * 72).status_code == 201

    def test_73_bytes_is_rejected_with_a_clear_message(self, client: TestClient):
        response = self._register(client, "a" * 73)
        assert response.status_code == 422
        assert "72 bytes" in response.json()["detail"][0]["msg"]

    def test_limit_counts_bytes_not_characters(self, client: TestClient):
        # 36 two-byte characters = 72 bytes (ok); 37 = 74 bytes (too long)
        assert self._register(client, "é" * 36).status_code == 201

    def test_multibyte_password_over_limit_is_rejected(self, client: TestClient):
        response = self._register(client, "é" * 37)
        assert response.status_code == 422

    def test_two_long_passwords_can_no_longer_collide(self, client: TestClient):
        """Without the limit, these two differ only after byte 72 and would
        hash identically."""
        shared = "x" * 72
        assert self._register(client, shared + "AAAA").status_code == 422
        assert self._register(client, shared + "BBBB").status_code == 422


class TestLoginPasswordLength:
    """Login applies the same ceiling as registration: no real password is
    longer, so an oversized one is refused before any hashing happens."""

    def _login(self, client: TestClient, password: str):
        return client.post(
            "/auth/login",
            json={"email": "login-len@example.com", "password": password},
        )

    def test_72_byte_password_can_still_log_in(self, client: TestClient):
        client.post(
            "/auth/register",
            json={
                "email": "login-len@example.com",
                "username": "loginlen",
                "password": "a" * 72,
            },
        )
        assert self._login(client, "a" * 72).status_code == 200

    def test_73_bytes_is_rejected(self, client: TestClient):
        response = self._login(client, "a" * 73)
        assert response.status_code == 422
        assert "72 bytes" in response.json()["detail"][0]["msg"]

    def test_huge_password_is_rejected(self, client: TestClient):
        assert self._login(client, "a" * 1_000_000).status_code == 422

    def test_multibyte_over_limit_is_rejected(self, client: TestClient):
        assert self._login(client, "é" * 37).status_code == 422
