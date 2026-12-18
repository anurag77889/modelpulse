from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# SECRET_KEY signs every login token: anyone who can guess it can forge a
# token for any user. These checks are a floor, not proof of strength. They
# catch a template or placeholder deployed by mistake, not every weak key a
# person could invent.
MIN_SECRET_KEY_LENGTH = 32  # 256 bits, the minimum for HS256 (RFC 7518, 3.2)
MIN_SECRET_KEY_DISTINCT_CHARS = 10
# Words that show a key was copied from a template instead of generated.
_PLACEHOLDER_WORDS = (
    "your_secret",
    "secret_key_here",
    "changeme",
    "change-me",
    "change_me",
    "example",
    "password",
    "testsecret",
)
_HOW_TO_GENERATE = (
    'Generate one with: python -c "import secrets; ' 'print(secrets.token_urlsafe(48))"'
)


def check_secret_key_strength(key: str) -> None:
    """
    Raise ValueError if `key` is unfit to sign production tokens.

    The messages never include the key, or anything about its length or
    contents, because validation errors end up in the container logs.
    """
    if len(key) < MIN_SECRET_KEY_LENGTH:
        raise ValueError(
            f"SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} characters "
            f"in production. {_HOW_TO_GENERATE}"
        )
    lowered = key.lower()
    if any(word in lowered for word in _PLACEHOLDER_WORDS):
        raise ValueError(
            "SECRET_KEY looks like a placeholder or example value, not a "
            f"generated one. {_HOW_TO_GENERATE}"
        )
    if len(set(key)) < MIN_SECRET_KEY_DISTINCT_CHARS:
        raise ValueError(
            f"SECRET_KEY is too repetitive: it needs at least "
            f"{MIN_SECRET_KEY_DISTINCT_CHARS} different characters. "
            f"{_HOW_TO_GENERATE}"
        )


class Settings(BaseSettings):
    APP_NAME: str = "Modelpulse"
    ENVIRONMENT: Literal["development", "test", "production"]
    DEBUG: bool = False
    TESTING: bool = False
    SECRET_KEY: str
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    # Rotating refresh tokens issued with user logins
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    # A refresh token re-presented this soon after it was used is treated as
    # a retry or double-submit (it gets a sibling token) rather than theft.
    # 0 makes reuse strict: any replay revokes the whole session.
    REFRESH_REUSE_GRACE_SECONDS: int = Field(default=10, ge=0)
    # Access tokens issued to machine clients (client credentials grant)
    CLIENT_TOKEN_EXPIRE_MINUTES: int = 15
    # Every access token is bound to this issuer and audience
    JWT_ISSUER: str = "modelpulse"
    JWT_AUDIENCE: str = "modelpulse-api"
    DATABASE_URL: str
    REDIS_URL: str
    REDIS_CACHE_TTL_SECONDS: int = 300
    # How long any Redis call (connecting or waiting for a reply) may take
    # before it fails. A Redis that stops answering, rather than refusing
    # connections, otherwise holds up every request that touches it: Celery's
    # broker has no limit at all (queueing a prediction's job hangs forever)
    # and redis-py's own default is 5 seconds, which can change between
    # versions. The cache, rate limiter and task queue all fall back when a
    # call errors, but only if it errors in reasonable time. Must be above 0.
    REDIS_TIMEOUT_SECONDS: float = Field(default=2.0, gt=0)
    CELERY_BROKER_URL: str = ""
    CELERY_RESULT_BACKEND: str = ""
    CELERY_TASK_SERIALIZER: str = "json"
    CELERY_RESULT_SERIALIZER: str = "json"
    CELERY_ACCEPT_CONTENT: list[str] = ["json"]
    # Browser origins allowed to call this API, e.g.
    # CORS_ORIGINS=["https://app.example.com"]
    CORS_ORIGINS: list[str] = []
    # Number of reverse proxies in front of the app that append to
    # X-Forwarded-For (1 = the AWS ALB). 0 ignores the header entirely.
    TRUSTED_PROXY_COUNT: int = Field(default=1, ge=0)
    # Smallest "normal wobble" drift scoring will assume, in confidence units
    # (confidence runs 0-1). Without a floor a model that always answers the
    # same value looks like it has no wobble at all, so no change could ever
    # be noticed; with a tiny wobble, harmless differences look enormous.
    # Must be above 0.
    DRIFT_MIN_SCALE: float = Field(default=0.01, gt=0)

    # ── Input drift (compares recent inputs with a frozen reference) ──────
    # How many of a model's first predictions form its reference, and the
    # bounds for re-pinning one by hand.
    DRIFT_REFERENCE_SIZE: int = Field(default=300, ge=50)
    DRIFT_REFERENCE_MIN: int = Field(default=200, ge=50)
    DRIFT_REFERENCE_MAX: int = Field(default=2000, ge=50)
    # The current window is the newest predictions made after the reference.
    # Below the first number there is too little data to score at all; below
    # the second the scores are shown but never raise an alert (a window of
    # 100 passes the alert line by chance about 6% of the time).
    DRIFT_WINDOW_MAX: int = Field(default=500, ge=50)
    DRIFT_WINDOW_MIN_SCORE: int = Field(default=100, ge=20)
    DRIFT_WINDOW_MIN_ALERT: int = Field(default=300, ge=20)
    # PSI (Population Stability Index) bands: under WATCH is fine, between
    # the two is worth watching, over ALERT has drifted.
    DRIFT_PSI_WATCH: float = Field(default=0.1, gt=0)
    DRIFT_PSI_ALERT: float = Field(default=0.25, gt=0)
    # Most features tracked per model (bounds report size).
    DRIFT_MAX_FEATURES: int = Field(default=50, ge=1)
    # How often the scheduled check runs.
    DRIFT_CHECK_INTERVAL_SECONDS: float = Field(default=3600.0, gt=0)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        # A failed validation otherwise prints a snippet of the values it was
        # given. Those include SECRET_KEY and the DATABASE_URL password, and
        # this error goes straight to the container logs.
        hide_input_in_errors=True,
    )

    @field_validator("SECRET_KEY", "DATABASE_URL", "REDIS_URL")
    @classmethod
    def validate_required_string(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be empty")
        return value

    @model_validator(mode="after")
    def validate_environment(self):
        if self.ENVIRONMENT == "production":
            if self.DEBUG:
                raise ValueError("DEBUG must be False in production")
            if self.TESTING:
                raise ValueError("TESTING must be False in production")
            if not self.CELERY_BROKER_URL.strip():
                raise ValueError("CELERY_BROKER_URL is required in production")
            if "*" in self.CORS_ORIGINS:
                raise ValueError("CORS_ORIGINS must not contain '*' in production")
            check_secret_key_strength(self.SECRET_KEY)

        return self


# Single instance imported across the app
settings = Settings()
