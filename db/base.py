"""SQLAlchemy Base and Database Session Configuration.

Architectural Viva Notes:
1. Shared Declarative Base: Centralizes metadata for both Part A (conversations) and
   Part B (inventory) models while maintaining code isolation.
2. SQLite Concurrency: Configures `check_same_thread=False` to safely handle asynchronous
   FastAPI request worker threads with SQLite.
"""

from typing import Generator
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from core.config import settings

# Engine configuration
connect_args = {}
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args["check_same_thread"] = False

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    echo=settings.DEBUG,
)

# Shared sessionmaker
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    """Declarative Base class for all ORM models across Part A and Part B."""
    pass


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Apply checked-in Alembic migrations."""
    from alembic import command
    from alembic.config import Config
    from core.config import settings
    if settings.APP_ENV == "production" and engine.dialect.name != "postgresql":
        raise RuntimeError("Production deployments require PostgreSQL.")
    migration_config = Config(str(__import__("pathlib").Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(migration_config, "head")
