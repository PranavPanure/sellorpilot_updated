from alembic import context
from sqlalchemy import engine_from_config, pool
from core.config import settings  # noqa: F401  (kept for migrations that read settings)
# The same URL the app will use. Migrations run first, from docker-entrypoint.sh,
# so a bare `postgres://` from a managed host has to be pointed at psycopg 3 here
# too - otherwise the deploy dies on `alembic upgrade head`, before the app that
# normalises it ever starts.
from db.base import DATABASE_URL, Base, ensure_version_table_width
import db.agent_models  # noqa: F401
import db.billing_models  # noqa: F401
import db.conversation_models  # noqa: F401
import db.inventory_models  # noqa: F401
import db.payout_models  # noqa: F401
import db.security_models  # noqa: F401
import db.tenant_models  # noqa: F401

config = context.config
config.set_main_option("sqlalchemy.url", DATABASE_URL.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline():
    context.configure(url=DATABASE_URL, target_metadata=target_metadata,
        literal_binds=True, dialect_opts={"paramstyle": "named"}, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    # Alembic hardcodes alembic_version.version_num as VARCHAR(32) when it creates
    # the table, and this project has a revision id longer than that. PostgreSQL
    # enforces the limit and aborts the upgrade; SQLite ignores it, which is why
    # this only ever broke on a real deployment. db.base widens the column, but it
    # was reached only through init_db() - the Python API. The container runs the
    # alembic CLI, which arrives here instead, so the widening has to happen here
    # too. It is idempotent, so the init_db() path calling it twice is harmless.
    ensure_version_table_width()

    connectable = engine_from_config(config.get_section(config.config_ini_section),
        prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata,
                          compare_type=True, compare_server_default=True)
        with context.begin_transaction():
            context.run_migrations()

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
