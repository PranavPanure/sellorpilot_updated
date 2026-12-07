"""Tests for Redis-backed webhook queue, exponential backoff retries, DLQ, and admin replay tool."""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.main import app
from api.webhook_worker import process_webhook_job, run_webhook_batch
from core.config import settings
from core.queue import RedisQueueUnavailableError, RedisWebhookQueue, WebhookJob, webhook_queue


@pytest.fixture(autouse=True)
def reset_queue(monkeypatch, tmp_path):
    """Ensure queue and DLQ are empty before and after each test."""
    import db.agent_models  # noqa: F401
    import db.conversation_models  # noqa: F401
    import db.inventory_models  # noqa: F401
    import db.tenant_models  # noqa: F401
    from db.base import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'queue-tests.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    monkeypatch.setattr("db.base.SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    webhook_queue.reset_for_tests()
    yield
    webhook_queue.reset_for_tests()
    engine.dispose()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def admin_headers():
    token = settings.SELLER_API_TOKEN or "test_seller_token_123"
    settings.SELLER_API_TOKEN = token
    return {
        "Authorization": f"Bearer {token}",
        "X-Tenant-Id": "default",
    }


def test_enqueue_and_dequeue_basic():
    """Enqueueing a job puts it into the queue and dequeueing retrieves it."""
    job = WebhookJob(
        event_type="shopify_webhook",
        tenant_id="tenant-queue-1",
        payload={"product": {"id": 123, "title": "Silk Scarf"}},
        headers={"x-shopify-topic": "products/create"},
    )
    job_id = webhook_queue.enqueue(job)
    assert job_id == job.job_id

    stats = webhook_queue.get_stats()
    assert stats["queued"] == 1
    assert stats["dlq"] == 0

    dequeued = webhook_queue.dequeue()
    assert dequeued is not None
    assert dequeued.job_id == job.job_id
    assert dequeued.event_type == "shopify_webhook"
    assert dequeued.tenant_id == "tenant-queue-1"
    assert dequeued.payload == {"product": {"id": 123, "title": "Silk Scarf"}}


def test_production_queue_refuses_in_memory_fallback(monkeypatch):
    class UnavailableRedis:
        def ping(self):
            raise ConnectionError("Redis unavailable")

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "USE_MOCKS", False)
    monkeypatch.setitem(
        sys.modules,
        "redis",
        SimpleNamespace(Redis=SimpleNamespace(from_url=lambda *args, **kwargs: UnavailableRedis())),
    )
    queue = RedisWebhookQueue()
    with pytest.raises(RedisQueueUnavailableError, match="in-memory jobs are not shared"):
        queue.enqueue(WebhookJob(event_type="meta_webhook"))


def test_retries_with_backoff_and_delayed_queue():
    """Failing jobs retry with exponential backoff before exhaustion."""
    job = WebhookJob(
        event_type="shopify_webhook",
        tenant_id="tenant-queue-1",
        payload={"test": "retry"},
        max_retries=3,
    )
    webhook_queue.enqueue(job)

    # First attempt fails -> retry #1 scheduled
    job_to_run = webhook_queue.dequeue()
    assert job_to_run is not None
    retried = webhook_queue.retry(job_to_run, error="NetworkTimeout")
    assert retried is True
    assert job_to_run.attempts == 1
    assert job_to_run.last_error == "NetworkTimeout"

    stats = webhook_queue.get_stats()
    assert stats["delayed"] == 1
    assert stats["dlq"] == 0

    # Second attempt fails -> retry #2 scheduled
    retried = webhook_queue.retry(job_to_run, error="ConnectionRefused")
    assert retried is True
    assert job_to_run.attempts == 2

    # Third attempt fails (attempts=3 >= max_retries=3) -> sent to DLQ
    retried = webhook_queue.retry(job_to_run, error="FatalDatabaseError")
    assert retried is False
    assert job_to_run.attempts == 3

    stats = webhook_queue.get_stats()
    assert stats["dlq"] == 1
    assert stats["queued"] == 0


def test_sentry_alert_on_dlq_exhaustion(monkeypatch):
    """When a job exhausts max retries, a Sentry event is captured with dlq_exhausted tag."""
    import sentry_sdk

    captured_messages = []

    monkeypatch.setattr(sentry_sdk, "is_initialized", lambda: True)
    monkeypatch.setattr(
        sentry_sdk,
        "capture_message",
        lambda msg, level=None: captured_messages.append({"message": msg, "level": level}),
    )

    job = WebhookJob(
        event_type="shopify_webhook",
        tenant_id="tenant-sentry",
        payload={"item": "alert_test"},
        max_retries=1,
    )
    webhook_queue.retry(job, error="CriticalFailure")
    assert len(captured_messages) == 1
    assert "CriticalFailure" in captured_messages[0]["message"]
    assert captured_messages[0]["level"] == "error"


def test_admin_api_queue_status_and_dlq(client, admin_headers):
    """Admin endpoints allow monitoring queue stats, listing DLQ, and inspecting single job."""
    # Seed 2 failed jobs to DLQ
    job1 = WebhookJob(
        job_id="dlq-job-1", event_type="shopify_webhook", tenant_id="t1", max_retries=1
    )
    job2 = WebhookJob(
        job_id="dlq-job-2", event_type="woocommerce_webhook", tenant_id="t2", max_retries=1
    )
    webhook_queue.retry(job1, error="Error 1")
    webhook_queue.retry(job2, error="Error 2")

    # 1. GET /admin/queue/status
    res_status = client.get("/admin/queue/status", headers=admin_headers)
    assert res_status.status_code == 200
    assert res_status.json()["status"] == "ok"
    assert res_status.json()["stats"]["dlq"] == 2

    # 2. GET /admin/queue/dlq
    res_dlq = client.get("/admin/queue/dlq?limit=10&offset=0", headers=admin_headers)
    assert res_dlq.status_code == 200
    items = res_dlq.json()["items"]
    assert len(items) == 2

    # 3. GET /admin/queue/dlq/{job_id}
    res_single = client.get("/admin/queue/dlq/dlq-job-1", headers=admin_headers)
    assert res_single.status_code == 200
    assert res_single.json()["job"]["job_id"] == "dlq-job-1"
    assert res_single.json()["job"]["last_error"] == "Error 1"

    # 4. Nonexistent job returns 404
    res_404 = client.get("/admin/queue/dlq/nonexistent-job-999", headers=admin_headers)
    assert res_404.status_code == 404


def test_admin_api_dlq_replay_single_and_all(client, admin_headers):
    """Admin replay endpoint can replay a specific job or all dead-lettered jobs."""
    job1 = WebhookJob(
        job_id="replay-1", event_type="shopify_webhook", tenant_id="t1", max_retries=1
    )
    job2 = WebhookJob(
        job_id="replay-2", event_type="woocommerce_webhook", tenant_id="t2", max_retries=1
    )
    webhook_queue.retry(job1, error="Err1")
    webhook_queue.retry(job2, error="Err2")
    assert webhook_queue.get_stats()["dlq"] == 2

    # 1. Replay single job
    res1 = client.post(
        "/admin/queue/dlq/replay", json={"job_id": "replay-1"}, headers=admin_headers
    )
    assert res1.status_code == 200
    assert res1.json()["replayed"] == 1
    assert webhook_queue.get_stats()["dlq"] == 1
    assert webhook_queue.get_stats()["queued"] == 1

    # 2. Replay all remaining jobs
    res2 = client.post("/admin/queue/dlq/replay", json={"replay_all": True}, headers=admin_headers)
    assert res2.status_code == 200
    assert res2.json()["replayed"] == 1
    assert webhook_queue.get_stats()["dlq"] == 0
    assert webhook_queue.get_stats()["queued"] == 2


def test_admin_api_dlq_purge(client, admin_headers):
    """Admin purge endpoint empties all DLQ items."""
    job1 = WebhookJob(job_id="purge-1", max_retries=1)
    job2 = WebhookJob(job_id="purge-2", max_retries=1)
    webhook_queue.retry(job1, error="Err")
    webhook_queue.retry(job2, error="Err")
    assert webhook_queue.get_stats()["dlq"] == 2

    res = client.delete("/admin/queue/dlq", headers=admin_headers)
    assert res.status_code == 200
    assert res.json()["purged"] == 2
    assert webhook_queue.get_stats()["dlq"] == 0


def test_cli_admin_replay_tool(monkeypatch, capsys):
    """CLI script scripts/replay_dlq.py executes --status, --list, --show, --replay, and --purge."""
    from scripts import replay_dlq

    # Seed 1 failed job
    job = WebhookJob(
        job_id="cli-job-123", event_type="shopify_webhook", tenant_id="cli-tenant", max_retries=1
    )
    webhook_queue.retry(job, error="CLITestError")

    # 1. --status
    monkeypatch.setattr(sys, "argv", ["replay_dlq.py", "--status"])
    replay_dlq.main()
    out = capsys.readouterr().out
    assert "SELLERPILOT WEBHOOK QUEUE STATUS" in out
    assert "Dead Letter (DLQ)" in out

    # 2. --list
    monkeypatch.setattr(sys, "argv", ["replay_dlq.py", "--list"])
    replay_dlq.main()
    out = capsys.readouterr().out
    assert "cli-job-123" in out
    assert "shopify_webhook" in out

    # 3. --show cli-job-123
    monkeypatch.setattr(sys, "argv", ["replay_dlq.py", "--show", "cli-job-123"])
    replay_dlq.main()
    out = capsys.readouterr().out
    assert "cli-job-123" in out
    assert "CLITestError" in out

    # 4. --replay cli-job-123
    monkeypatch.setattr(sys, "argv", ["replay_dlq.py", "--replay", "cli-job-123"])
    replay_dlq.main()
    out = capsys.readouterr().out
    assert "Successfully replayed job 'cli-job-123'" in out
    assert webhook_queue.get_stats()["dlq"] == 0
    assert webhook_queue.get_stats()["queued"] == 1

    # 5. Re-seed and --purge -y
    job2 = WebhookJob(job_id="cli-job-456", max_retries=1)
    webhook_queue.retry(job2, error="Err")
    monkeypatch.setattr(sys, "argv", ["replay_dlq.py", "--purge", "-y"])
    replay_dlq.main()
    out = capsys.readouterr().out
    assert "Purged 1 dead-lettered jobs" in out
    assert webhook_queue.get_stats()["dlq"] == 0
