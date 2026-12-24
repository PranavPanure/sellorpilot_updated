"""Keep offline test behavior explicit and isolated from local deployment settings."""
import pathlib
import tempfile

import pytest
from core.config import settings

# Set before test modules import the FastAPI app so its startup lifecycle is offline.
# Production configuration remains the application's default outside pytest.
settings.APP_ENV = "development"
settings.USE_MOCKS = True
settings.TELEGRAM_TYPING_INDICATOR = False

# Blank provider credentials so no test run can bind a live client and bill real calls.
# Agents build their own clients at construction time and read these settings directly,
# so a key present in the developer's .env would otherwise leak into the suite.
# Live provider verification stays opt-in through `pytest -m live`.
settings.ANTHROPIC_API_KEY = ""
settings.GEMINI_API_KEY = ""

# Keep the suite off the real Telegram Bot API. Every TestClient runs the application
# lifespan, which starts the polling worker when TELEGRAM_POLLING_ENABLED is set - and a
# developer with polling enabled in .env had the suite long-poll their own live bot,
# stealing updates from their running app and provoking 409 conflicts on both sides
# (Telegram serves getUpdates to one poller per bot). Blanking the token too stops the
# development env fallback resolving it for a tenant the test database does not have.
# Tests that exercise polling set both explicitly through their own fixtures.
settings.TELEGRAM_POLLING_ENABLED = False
settings.TELEGRAM_BOT_TOKEN = ""

# Give the suite its own throwaway database, set before anything imports db.base, which
# builds the engine from this value at import time. Tests used to share the developer's
# sellerpilot_app.db: every run left demo tenants and conversations behind in it, so the
# app's Conversations tab filled up with fixture threads that looked like real customer
# chats. Isolating the file keeps a test run from touching real data at all.
_TEST_DB = pathlib.Path(tempfile.gettempdir()) / "sellerpilot_pytest.db"
_TEST_DB.unlink(missing_ok=True)  # start each session from an empty schema
settings.DATABASE_URL = f"sqlite:///{_TEST_DB.as_posix()}"


@pytest.fixture(scope="session", autouse=True)
def database_schema():
    """Create the schema up front, so a test file passes alone and not only after another."""
    from db.base import init_db
    init_db()


@pytest.fixture(autouse=True)
def clean_monthly_usage_limits():
    """Ensure monthly conversation usage limits do not leak across test runs in local DB."""
    from db.base import SessionLocal
    from db.billing_models import TenantMonthlyUsageORM
    try:
        with SessionLocal() as db:
            db.query(TenantMonthlyUsageORM).filter_by(tenant_id="default").delete()
            db.commit()
    except Exception:
        pass
    yield

