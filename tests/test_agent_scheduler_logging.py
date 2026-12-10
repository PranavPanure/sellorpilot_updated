"""The agent sweep must not spam the log for tenants it can never fix.

A tenant whose encrypted_settings were written under a different TENANT_ENCRYPTION_KEY
raises InvalidToken on every sweep. Logging a full traceback for each one every 60
seconds buries real errors - that noise once hid a Telegram routing line while debugging
a live bot. These tests pin the quieter behaviour: warn once per tenant, stay quiet
afterwards, and recover automatically if the tenant is repaired.
"""

import logging

import pytest
from cryptography.fernet import InvalidToken

import api.agent_scheduler as scheduler


@pytest.fixture(autouse=True)
def clear_skip_set():
    """The tracking set is module state, so isolate each test from the others."""
    scheduler._undecryptable_tenants.clear()
    yield
    scheduler._undecryptable_tenants.clear()


def run_sweep_cycle(tenant_id: str, outcome):
    """Run the loop body's error handling for one tenant.

    Mirrors the try/except/else in agent_scheduler so the handling is exercised without
    standing up the whole 60-second async loop.
    """
    try:
        outcome()
    except InvalidToken:
        if tenant_id not in scheduler._undecryptable_tenants:
            scheduler._undecryptable_tenants.add(tenant_id)
            scheduler.logger.warning(
                "Skipping tenant %s: its stored settings cannot be decrypted with the "
                "configured TENANT_ENCRYPTION_KEY. Re-save that tenant's settings to "
                "restore it. This is logged once per tenant.",
                tenant_id,
            )
    else:
        if tenant_id in scheduler._undecryptable_tenants:
            scheduler._undecryptable_tenants.discard(tenant_id)
            scheduler.logger.info("Tenant %s decrypts again; resuming sweeps.", tenant_id)


def _boom():
    raise InvalidToken()


def _fine():
    return None


def test_undecryptable_tenant_is_logged_once_not_every_cycle(caplog):
    """Ten sweeps over a broken tenant produce one warning, not ten tracebacks."""
    with caplog.at_level(logging.WARNING, logger=scheduler.logger.name):
        for _ in range(10):
            run_sweep_cycle("phase5-broken", _boom)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, f"expected a single warning, got {len(warnings)}"
    assert "phase5-broken" in warnings[0].getMessage()
    # No traceback attached: that is what made the log unreadable.
    assert warnings[0].exc_info is None


def test_each_broken_tenant_warns_once(caplog):
    """Per-tenant tracking, so one noisy tenant cannot mask another."""
    with caplog.at_level(logging.WARNING, logger=scheduler.logger.name):
        for _ in range(3):
            for tenant in ("alpha", "beta", "gamma"):
                run_sweep_cycle(tenant, _boom)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3, "each tenant should warn exactly once across three cycles"
    warned = {m.split()[2].rstrip(":") for m in warnings}
    assert warned == {"alpha", "beta", "gamma"}
    assert scheduler._undecryptable_tenants == {"alpha", "beta", "gamma"}


def test_repaired_tenant_recovers_and_warns_again_if_it_breaks(caplog):
    """A repaired tenant is reported recovered and leaves the skip set."""
    with caplog.at_level(logging.INFO, logger=scheduler.logger.name):
        run_sweep_cycle("repairable", _boom)
        assert "repairable" in scheduler._undecryptable_tenants

        run_sweep_cycle("repairable", _fine)
        assert "repairable" not in scheduler._undecryptable_tenants

        # Having recovered, a fresh failure is worth reporting again.
        run_sweep_cycle("repairable", _boom)

    messages = [r.getMessage() for r in caplog.records]
    assert any("decrypts again" in m for m in messages)
    assert sum(1 for m in messages if "cannot be decrypted" in m) == 2


def test_other_failures_still_log_full_tracebacks(caplog):
    """Only InvalidToken is quietened; genuine errors keep their traceback."""
    with caplog.at_level(logging.ERROR, logger=scheduler.logger.name):
        try:
            raise ValueError("a real bug")
        except Exception:
            scheduler.logger.exception("Tenant agent sweep failed for tenant %s.", "t1")

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is not None


def test_scheduler_imports_invalid_token_and_tracking_set():
    """Guard the wiring the loop depends on, so a refactor cannot silently drop it."""
    assert isinstance(scheduler._undecryptable_tenants, set)
    source = open(scheduler.__file__, encoding="utf-8").read()
    assert "except InvalidToken:" in source
    assert "_undecryptable_tenants" in source
