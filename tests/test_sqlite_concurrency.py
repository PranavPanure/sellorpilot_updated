"""The SQLite settings that keep a chat order from failing under a second reader.

A live Telegram checkout lost an order at the final step: the reservation UPDATE raised
"database is locked" because the workspace was polling conversations at the same time,
the whole turn rolled back, and the customer got no reply at all. These tests pin the
two settings that prevent it.
"""

from sqlalchemy import text

from db.base import SQLITE_BUSY_TIMEOUT_SECONDS, SessionLocal, engine


def test_sqlite_runs_in_wal_mode():
    """WAL lets readers and one writer work at once; the default mode does not."""
    if engine.dialect.name != "sqlite":
        return
    with engine.connect() as connection:
        mode = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
    assert str(mode).lower() == "wal"


def test_sqlite_waits_for_a_busy_database_instead_of_failing():
    """Remaining contention becomes a short wait, not an error mid-checkout."""
    if engine.dialect.name != "sqlite":
        return
    with engine.connect() as connection:
        busy_timeout = int(connection.exec_driver_sql("PRAGMA busy_timeout").scalar())
    assert busy_timeout == SQLITE_BUSY_TIMEOUT_SECONDS * 1000
    assert busy_timeout >= 10_000


def test_a_write_succeeds_while_another_session_reads():
    """The shape of the failure: a reader open at the same time as an order write."""
    reader = SessionLocal()
    writer = SessionLocal()
    try:
        writer.execute(text("CREATE TABLE IF NOT EXISTS lock_probe (id INTEGER PRIMARY KEY)"))
        writer.commit()
        reader.execute(text("SELECT COUNT(*) FROM lock_probe")).scalar()
        # Takes the same write lock the reservation UPDATE needed.
        writer.execute(text("INSERT INTO lock_probe (id) VALUES (1)"))
        writer.commit()
    finally:
        reader.rollback()
        reader.close()
        writer.execute(text("DROP TABLE IF EXISTS lock_probe"))
        writer.commit()
        writer.close()
