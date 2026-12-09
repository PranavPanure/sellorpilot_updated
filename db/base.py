"""SQLAlchemy Base and Database Session Configuration.

Architectural Viva Notes:
1. Shared Declarative Base: Centralizes metadata for both Part A (conversations) and
   Part B (inventory) models while maintaining code isolation.
2. SQLite Concurrency: Configures `check_same_thread=False` to safely handle asynchronous
   FastAPI request worker threads with SQLite.
"""

from typing import Generator
from sqlalchemy import create_engine, inspect, text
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


# Alembic hardcodes alembic_version.version_num as VARCHAR(32)
# (see alembic/ddl/impl.py::version_table_impl, no option overrides it). PostgreSQL
# enforces that limit, so a revision id longer than 32 characters - such as
# "0007_product_variants_and_ecommerce_providers" - aborts the upgrade, while SQLite
# ignores the length entirely. Pre-creating the table with a wider column keeps every
# existing revision id valid: Alembic reuses the table it finds instead of creating one.
VERSION_NUM_WIDTH = 255


def ensure_version_table_width() -> None:
    """Make alembic_version.version_num wide enough for this project's revision ids."""
    with engine.begin() as connection:
        has_table = inspect(connection).has_table("alembic_version")
        if not has_table:
            connection.execute(text(
                f"CREATE TABLE alembic_version (version_num VARCHAR({VERSION_NUM_WIDTH}) "
                "NOT NULL, CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
            ))
            return
        if connection.dialect.name != "postgresql":
            # SQLite does not enforce VARCHAR length, so an existing table is fine.
            return
        current = connection.execute(text(
            "SELECT character_maximum_length FROM information_schema.columns "
            "WHERE table_name = 'alembic_version' AND column_name = 'version_num'"
        )).scalar()
        if current is not None and current < VERSION_NUM_WIDTH:
            connection.execute(text(
                "ALTER TABLE alembic_version ALTER COLUMN version_num "
                f"TYPE VARCHAR({VERSION_NUM_WIDTH})"
            ))


def init_db() -> None:
    """Apply checked-in Alembic migrations."""
    from alembic import command
    from alembic.config import Config
    from core.config import settings
    if settings.APP_ENV == "production" and engine.dialect.name != "postgresql":
        raise RuntimeError("Production deployments require PostgreSQL.")
    ensure_version_table_width()
    migration_config = Config(str(__import__("pathlib").Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(migration_config, "head")
