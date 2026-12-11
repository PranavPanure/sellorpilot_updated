"""The alembic_version column has to hold this project's longest revision id.

Alembic creates alembic_version.version_num as VARCHAR(32) and offers no option
to change it. This project has a revision id of 45 characters. SQLite ignores a
declared length, so the mismatch is invisible in development; PostgreSQL enforces
it and aborts the upgrade, which is how a deploy first failed.

db.base.ensure_version_table_width() pre-creates the table wider so Alembic finds
one and reuses it. These tests cover the two ways that protection can rot: the
widening stops being reachable from the path that actually runs in the container,
or Alembic stops reusing the table it finds.
"""
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from db.base import VERSION_NUM_WIDTH

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VERSIONS = PROJECT_ROOT / "alembic" / "versions"
ALEMBIC_DEFAULT_WIDTH = 32


def revision_ids():
    found = []
    for path in sorted(VERSIONS.glob("*.py")):
        match = re.search(r'^revision(?::\s*str)?\s*=\s*["\']([^"\']+)', path.read_text(encoding="utf-8"), re.M)
        if match:
            found.append((path.name, match.group(1)))
    return found


def test_there_are_revisions_to_check():
    assert revision_ids(), "no migrations found, so the rest of this file proves nothing"


def test_every_revision_id_fits_the_widened_column():
    too_long = [(name, rev) for name, rev in revision_ids() if len(rev) > VERSION_NUM_WIDTH]
    assert not too_long, f"revision ids longer than VARCHAR({VERSION_NUM_WIDTH}): {too_long}"


def test_the_widening_is_load_bearing():
    """If every id fit in 32 chars the protection would be dead code, and silently
    removing it would break nothing here while still breaking a real deployment."""
    longest = max(len(rev) for _, rev in revision_ids())
    assert longest > ALEMBIC_DEFAULT_WIDTH, (
        "every revision id now fits Alembic's default VARCHAR(32). If that is "
        "deliberate, delete ensure_version_table_width() and this file together "
        "rather than leaving an untested mechanism in place."
    )


def _declared_width(database_path: Path) -> int | None:
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute("PRAGMA table_info(alembic_version)").fetchall()
    finally:
        connection.close()
    for _, name, declared_type, *_ in rows:
        if name == "version_num":
            match = re.search(r"\((\d+)\)", declared_type)
            return int(match.group(1)) if match else None
    return None


def test_the_cli_path_leaves_the_column_wide(tmp_path):
    """The container runs `python -m alembic upgrade head`, not init_db(). That
    path goes through alembic/env.py, so the widening has to happen there. A
    column still 32 wide afterwards means Alembic created the table itself."""
    database = tmp_path / "width.db"
    environment = dict(os.environ, DATABASE_URL=f"sqlite:///{database}", APP_ENV="development")
    environment.pop("RUN_MIGRATIONS", None)

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
        cwd=PROJECT_ROOT, env=environment, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, f"alembic upgrade head failed:\n{result.stdout}\n{result.stderr}"

    width = _declared_width(database)
    assert width == VERSION_NUM_WIDTH, (
        f"alembic_version.version_num is VARCHAR({width}), expected "
        f"VARCHAR({VERSION_NUM_WIDTH}). The CLI path is not widening the table, so "
        "a revision id over 32 characters will abort the upgrade on PostgreSQL."
    )
