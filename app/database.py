from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
)

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


class Base(DeclarativeBase):
    """All ORM models will inherit from this."""

    pass


def get_db():
    """
    Dependency that provides a DB session per request
    and always closes it when done — even on errors.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
