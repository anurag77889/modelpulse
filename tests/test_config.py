import secrets

import pytest
from pydantic import ValidationError

from app.config import Settings

SETTINGS_ENV_VARS = (
    "APP_NAME",
    "ENVIRONMENT",
    "DEBUG",
    "TESTING",
    "SECRET_KEY",
    "ALGORITHM",
    "ACCESS_TOKEN_EXPIRE_MINUTES",
    "DATABASE_URL",
    "REDIS_URL",
    "REDIS_CACHE_TTL_SECONDS",
    "REDIS_TIMEOUT_SECONDS",
    "CELERY_BROKER_URL",
    "CELERY_RESULT_BACKEND",
    "CELERY_TASK_SERIALIZER",
    "CELERY_RESULT_SERIALIZER",
    "CELERY_ACCEPT_CONTENT",
    "CORS_ORIGINS",
    "TRUSTED_PROXY_COUNT",
    "DRIFT_MIN_SCALE",
    "REFRESH_TOKEN_EXPIRE_DAYS",
    "REFRESH_REUSE_GRACE_SECONDS",
    "CLIENT_TOKEN_EXPIRE_MINUTES",
    "JWT_ISSUER",
    "JWT_AUDIENCE",
)


@pytest.fixture(autouse=True)
def isolate_settings_environment(monkeypatch):
    for variable in SETTINGS_ENV_VARS:
        monkeypatch.delenv(variable, raising=False)


# Shaped like a real generated key (43 characters), so production tests
# pass the SECRET_KEY strength guard unless they are testing it.
STRONG_KEY = "pbwzDw91wYZHKr2LbzVFI08U2V5KSGsbZ7fwOf1R9b8"

BASE_SETTINGS = {
    "ENVIRONMENT": "test",
    "SECRET_KEY": STRONG_KEY,
    "DATABASE_URL": (
        "postgresql+psycopg://postgres:postgres@localhost:5432/modelpulse_test"
    ),
    "REDIS_URL": "redis://localhost:6379/15",
    "DEBUG": False,
    "TESTING": False,
}


def make_settings(**values):
    return Settings(_env_file=None, **values)


def test_valid_test_settings():
    settings = make_settings(**BASE_SETTINGS)

    assert settings.ENVIRONMENT == "test"
    assert settings.DEBUG is False
    assert settings.TESTING is False


def test_missing_secret_key_fails():
    config = {**BASE_SETTINGS}
    config.pop("SECRET_KEY")

    with pytest.raises(ValidationError):
        make_settings(**config)


def test_missing_database_url_fails():
    config = {**BASE_SETTINGS}
    config.pop("DATABASE_URL")

    with pytest.raises(ValidationError):
        make_settings(**config)


def test_missing_redis_url_fails():
    config = {**BASE_SETTINGS}
    config.pop("REDIS_URL")

    with pytest.raises(ValidationError):
        make_settings(**config)


def test_empty_secret_key_fails():
    config = {**BASE_SETTINGS, "SECRET_KEY": "   "}

    with pytest.raises(ValidationError):
        make_settings(**config)


def test_invalid_environment_fails():
    config = {**BASE_SETTINGS, "ENVIRONMENT": "staging"}

    with pytest.raises(ValidationError):
        make_settings(**config)


def test_production_requires_celery_broker():
    config = {**BASE_SETTINGS, "ENVIRONMENT": "production"}

    with pytest.raises(ValidationError, match="CELERY_BROKER_URL"):
        make_settings(**config)


def test_production_rejects_debug():
    config = {
        **BASE_SETTINGS,
        "ENVIRONMENT": "production",
        "CELERY_BROKER_URL": "redis://localhost:6379/0",
        "DEBUG": True,
    }

    with pytest.raises(ValidationError, match="DEBUG"):
        make_settings(**config)


def test_production_rejects_testing():
    config = {
        **BASE_SETTINGS,
        "ENVIRONMENT": "production",
        "CELERY_BROKER_URL": "redis://localhost:6379/0",
        "TESTING": True,
    }

    with pytest.raises(ValidationError, match="TESTING"):
        make_settings(**config)


def test_valid_production_settings():
    config = {
        **BASE_SETTINGS,
        "ENVIRONMENT": "production",
        "CELERY_BROKER_URL": "redis://localhost:6379/0",
    }

    settings = make_settings(**config)

    assert settings.ENVIRONMENT == "production"
    assert settings.DEBUG is False
    assert settings.TESTING is False


def test_production_rejects_wildcard_cors():
    config = {
        **BASE_SETTINGS,
        "ENVIRONMENT": "production",
        "CELERY_BROKER_URL": "redis://localhost:6379/0",
        "CORS_ORIGINS": ["*"],
    }

    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        make_settings(**config)


def test_production_allows_explicit_cors_origins():
    config = {
        **BASE_SETTINGS,
        "ENVIRONMENT": "production",
        "CELERY_BROKER_URL": "redis://localhost:6379/0",
        "CORS_ORIGINS": ["https://app.example.com"],
    }

    settings = make_settings(**config)

    assert settings.CORS_ORIGINS == ["https://app.example.com"]


def test_trusted_proxy_count_defaults_to_one():
    assert make_settings(**BASE_SETTINGS).TRUSTED_PROXY_COUNT == 1


def test_negative_trusted_proxy_count_fails():
    with pytest.raises(ValidationError, match="TRUSTED_PROXY_COUNT"):
        make_settings(**BASE_SETTINGS, TRUSTED_PROXY_COUNT=-1)


def test_refresh_reuse_grace_defaults_to_ten_seconds():
    assert make_settings(**BASE_SETTINGS).REFRESH_REUSE_GRACE_SECONDS == 10


def test_refresh_reuse_grace_can_be_disabled():
    settings = make_settings(**BASE_SETTINGS, REFRESH_REUSE_GRACE_SECONDS=0)
    assert settings.REFRESH_REUSE_GRACE_SECONDS == 0


def test_negative_refresh_reuse_grace_fails():
    with pytest.raises(ValidationError, match="REFRESH_REUSE_GRACE_SECONDS"):
        make_settings(**BASE_SETTINGS, REFRESH_REUSE_GRACE_SECONDS=-1)


def test_drift_min_scale_defaults_to_one_percentage_point():
    assert make_settings(**BASE_SETTINGS).DRIFT_MIN_SCALE == 0.01


def test_drift_min_scale_can_be_changed():
    settings = make_settings(**BASE_SETTINGS, DRIFT_MIN_SCALE=0.05)
    assert settings.DRIFT_MIN_SCALE == 0.05


@pytest.mark.parametrize("value", [0, -0.01])
def test_drift_min_scale_must_be_above_zero(value):
    """A zero floor would bring back the division-by-nothing blind spot."""
    with pytest.raises(ValidationError, match="DRIFT_MIN_SCALE"):
        make_settings(**BASE_SETTINGS, DRIFT_MIN_SCALE=value)


def test_config_errors_do_not_echo_the_values_they_were_given():
    """A failed guard is printed to the container logs. It must not repeat
    SECRET_KEY, the database password or any other setting it was given."""
    secret = "SECRET-VALUE-THAT-MUST-NOT-LEAK"
    config = {
        **BASE_SETTINGS,
        "ENVIRONMENT": "production",
        "CELERY_BROKER_URL": "redis://localhost:6379/1",
        "DEBUG": True,  # makes a production guard fail
        "SECRET_KEY": secret,
        "DATABASE_URL": "postgresql+psycopg://app:DB-PASSWORD-MUST-NOT-LEAK@db/app",
    }

    with pytest.raises(ValidationError) as caught:
        make_settings(**config)

    message = str(caught.value)
    assert "DEBUG must be False in production" in message  # still says why
    assert "input_value" not in message
    assert secret not in message
    assert "DB-PASSWORD-MUST-NOT-LEAK" not in message


def production(**overrides):
    """Production settings that are valid in every way except what is overridden."""
    return make_settings(
        **{
            **BASE_SETTINGS,
            "ENVIRONMENT": "production",
            "CELERY_BROKER_URL": "redis://localhost:6379/0",
            **overrides,
        }
    )


class TestProductionSecretKey:
    def test_a_generated_key_is_accepted(self):
        assert production(SECRET_KEY=STRONG_KEY).SECRET_KEY == STRONG_KEY

    def test_what_the_documented_command_produces_is_accepted(self):
        """The advice in the error message must itself pass the guard."""
        for _ in range(100):
            production(SECRET_KEY=secrets.token_urlsafe(48))

    def test_exactly_32_characters_is_accepted(self):
        key = STRONG_KEY[:32]
        assert len(key) == 32
        production(SECRET_KEY=key)

    def test_31_characters_is_rejected(self):
        with pytest.raises(ValidationError, match="at least 32 characters"):
            production(SECRET_KEY=STRONG_KEY[:31])

    @pytest.mark.parametrize(
        "key",
        [
            "YOUR_SECRET_KEY_HERE",  # the placeholder in .env.example
            "testsecretkey",  # what CI uses
            "test-secret-key",
            "x",
        ],
    )
    def test_short_keys_are_rejected(self, key):
        with pytest.raises(ValidationError, match="SECRET_KEY"):
            production(SECRET_KEY=key)

    @pytest.mark.parametrize(
        "key",
        [
            "your-secret_KEY-change-me-please-x9q",  # template, long enough
            "Your_Secret_Key_Replace_With_Random_77",
            "xK9q2LmPASSWORDvRt1Yb6Wd3Fg5Js0Pa44tt",  # word, any capitals
            "ChangeMe-ChangeMe-Z8x7Q6w5E4r3T2y1",
            "this-is-an-EXAMPLE-key-4f8a2c91d3e7b0",
        ],
    )
    def test_placeholder_words_are_rejected_even_when_long_enough(self, key):
        assert len(key) >= 32
        with pytest.raises(ValidationError, match="placeholder"):
            production(SECRET_KEY=key)

    @pytest.mark.parametrize(
        "key",
        ["a" * 40, "ab" * 20, "012345" * 8, "abcdefghi" * 5],  # 1, 2, 6, 9 kinds
    )
    def test_repetitive_keys_are_rejected(self, key):
        with pytest.raises(ValidationError, match="too repetitive"):
            production(SECRET_KEY=key)

    def test_ten_different_characters_is_enough_variety(self):
        production(SECRET_KEY="0123456789" * 4)

    def test_the_error_explains_how_to_generate_a_key(self):
        with pytest.raises(ValidationError, match="token_urlsafe"):
            production(SECRET_KEY="short")

    def test_the_error_never_contains_the_key(self):
        weak = "WEAK-KEY-THAT-MUST-NOT-LEAK"  # 27 chars: too short
        with pytest.raises(ValidationError) as caught:
            production(SECRET_KEY=weak)

        message = str(caught.value)
        assert "SECRET_KEY must be at least 32" in message
        assert weak not in message
        assert "input_value" not in message

    @pytest.mark.parametrize("environment", ["test", "development"])
    def test_weak_keys_are_still_fine_outside_production(self, environment):
        settings = make_settings(
            **{**BASE_SETTINGS, "ENVIRONMENT": environment, "SECRET_KEY": "x"}
        )
        assert settings.SECRET_KEY == "x"

    def test_other_production_guards_still_report_first(self):
        """A weak key must not hide the more specific message about DEBUG."""
        with pytest.raises(ValidationError, match="DEBUG must be False"):
            production(SECRET_KEY="short", DEBUG=True)


def test_redis_timeout_defaults_to_two_seconds():
    assert make_settings(**BASE_SETTINGS).REDIS_TIMEOUT_SECONDS == 2.0


def test_redis_timeout_can_be_set():
    settings = make_settings(**BASE_SETTINGS, REDIS_TIMEOUT_SECONDS=0.5)
    assert settings.REDIS_TIMEOUT_SECONDS == 0.5


@pytest.mark.parametrize("value", [0, -1, -0.5])
def test_redis_timeout_must_be_above_zero(value):
    """0 would mean "no limit" to some clients, the exact hang this prevents."""
    with pytest.raises(ValidationError, match="REDIS_TIMEOUT_SECONDS"):
        make_settings(**BASE_SETTINGS, REDIS_TIMEOUT_SECONDS=value)
