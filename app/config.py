from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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

        return self


# Single instance imported across the app
settings = Settings()
