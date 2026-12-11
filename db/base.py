"""SQLAlchemy Base and Database Session Configuration.

Architectural Viva Notes:
1. Shared Declarative Base: Centralizes metadata for both Part A (conversations) and
   Part B (inventory) models while maintaining code isolation.
2. SQLite Concurrency: Configures `check_same_thread=False` to safely handle asynchronous
   FastAPI request worker threads with SQLite.
"""

from typing import Any, Generator
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from core.config import settings

# How long a statement waits for a competing writer before giving up. SQLite's own
# default is five seconds, which a chat checkout can exceed while the dashboard polls:
# the reservation UPDATE then failed with "database is locked", the customer's order was
# never written and no reply was sent at all.
SQLITE_BUSY_TIMEOUT_SECONDS = 30


def normalise_database_url(url: str) -> str:
    """Point a bare PostgreSQL URL at psycopg 3, the only driver installed here.

    Managed hosts - Render, Railway, Heroku, Fly - hand out `postgres://` or
    `postgresql://`. SQLAlchemy reads a bare prefix as a request for psycopg2,
    which this project does not ship, so the app would die at import with
    ModuleNotFoundError before any log line explained why. Rewriting the prefix
    keeps those URLs usable as given; one that already names its driver, such as
    `postgresql+psycopg://` from compose.yaml, is left exactly as it is.
    """
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


DATABASE_URL = normalise_database_url(settings.DATABASE_URL)

# Engine configuration
connect_args: dict[str, Any] = {}
if DATABASE_URL.startswith("sqlite"):
    connect_args["check_same_thread"] = False
    connect_args["timeout"] = SQLITE_BUSY_TIMEOUT_SECONDS

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    echo=settings.DEBUG,
)


@event.listens_for(engine, "connect")
def _apply_sqlite_pragmas(dbapi_connection, connection_record) -> None:
    """Let readers and a writer share the database instead of locking each other out.

    In SQLite's default rollback-journal mode a single reader blocks every writer, so
    the workspace polling conversations was enough to make an order write fail. WAL
    keeps readers out of the writer's way, and the busy timeout makes the remaining
    contention a short wait rather than an error.
    """
    if engine.dialect.name != "sqlite":
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")
    finally:
        cursor.close()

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
