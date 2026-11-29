from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, field_validator

BCRYPT_MAX_PASSWORD_BYTES = 72


class UserCreate(BaseModel):
    """Used when registering a new user."""

    email: EmailStr
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=8)

    @field_validator("password")
    @classmethod
    def password_fits_bcrypt(cls, value: str) -> str:
        # bcrypt only reads the first 72 bytes. Accepting more would let two
        # different long passwords hash identically, silently weakening them.
        if len(value.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
            raise ValueError(
                f"password must be at most {BCRYPT_MAX_PASSWORD_BYTES} bytes "
                "when UTF-8 encoded (bcrypt ignores anything longer)"
            )
        return value


class UserLogin(BaseModel):
    """Used when logging in."""

    email: EmailStr
    password: str


class UserResponse(BaseModel):
    """Returned to the client — never includes password."""

    id: int
    email: str
    username: str
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}  # noqa: E501
