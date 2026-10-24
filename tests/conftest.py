"""Keep offline test behavior explicit and isolated from local deployment settings."""

from core.config import settings

# Set before test modules import the FastAPI app so its startup lifecycle is offline.
# Production configuration remains the application's default outside pytest.
settings.APP_ENV = "development"
settings.USE_MOCKS = True


import pytest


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

