"""Keep offline test behavior explicit and isolated from local deployment settings."""
import pytest
from core.config import settings

# Set before test modules import the FastAPI app so its startup lifecycle is offline.
# Production configuration remains the application's default outside pytest.
settings.APP_ENV = "development"
settings.USE_MOCKS = True

# Blank provider credentials so no test run can bind a live client and bill real calls.
# Agents build their own clients at construction time and read these settings directly,
# so a key present in the developer's .env would otherwise leak into the suite.
# Live provider verification stays opt-in through `pytest -m live`.
settings.ANTHROPIC_API_KEY = ""
settings.GEMINI_API_KEY = ""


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

