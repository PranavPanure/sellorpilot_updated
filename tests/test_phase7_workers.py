"""Outbox claim, retry, escalation, and inventory event worker tests."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.schemas import AgentAction, Intent
from core.time import utcnow
from db.base import Base
from db.agent_models import WebhookOutboxORM
from db.inventory_models import InventoryAlertORM
from db.tenant_scope import current_tenant_id


@pytest.fixture
def worker_db(monkeypatch):
    import db.agent_models  # noqa: F401
    import db.inventory_models  # noqa: F401
    import db.conversation_models  # noqa: F401
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("api.meta_worker.SessionLocal", sessions)
    token = current_tenant_id.set("default")
    try:
        yield sessions
    finally:
        current_tenant_id.reset(token)
        Base.metadata.drop_all(engine)
        engine.dispose()


def _add_event(sessions, event_type, payload, key):
    with sessions() as db:
        db.add(WebhookOutboxORM(tenant_id="default", event_key=key, event_type=event_type,
            payload=json.dumps(payload), status="pending", available_at=utcnow()))
        db.commit()


def test_outbox_dispatches_escalations_unknown_events_and_retries(worker_db, monkeypatch):
    from api.meta_worker import run_outbox_batch

    _add_event(worker_db, "seller_escalation", {"conversation_id": None, "reason": "Review"}, "notify-1")
    _add_event(worker_db, "future-event", {}, "unknown-1")
    sent = []
    monkeypatch.setattr("api.meta_worker.send_seller_notification", lambda **kwargs: sent.append(kwargs) or True)
    assert run_outbox_batch(SimpleNamespace(state=SimpleNamespace()), limit=2) == 2
    with worker_db() as db:
        rows = {row.event_key: row for row in db.query(WebhookOutboxORM).all()}
        assert rows["notify-1"].status == "processed"
        assert rows["unknown-1"].status == "skipped"
    assert sent[0]["message"] and sent[0]["conversation_id"] is None

    _add_event(worker_db, "seller_escalation", {"conversation_id": 3, "reason": "Retry"}, "notify-fail")
    def fail(**kwargs): raise RuntimeError("SMTP offline")
    monkeypatch.setattr("api.meta_worker.send_seller_notification", fail)
    assert run_outbox_batch(SimpleNamespace(state=SimpleNamespace()), limit=1) == 0
    with worker_db() as db:
        retry = db.query(WebhookOutboxORM).filter_by(event_key="notify-fail").one()
        assert retry.status == "pending" and retry.last_error == "RuntimeError"
        assert retry.attempts == 1 and retry.claimed_at is None


def test_inventory_outbox_dispatch_marks_alert_and_queues_escalation(worker_db):
    from api.meta_worker import run_outbox_batch

    with worker_db() as db:
        alert = InventoryAlertORM(tenant_id="default", product_id="sku", type="low_stock",
                                  message="Low", resolved=False)
        db.add(alert)
        db.flush()
        alert_id = alert.id
        db.add(WebhookOutboxORM(tenant_id="default", event_key="inventory-1", event_type="inventory_alert",
            payload=json.dumps({"alert_id": alert_id, "product_id": "sku"}), status="pending", available_at=utcnow()))
        db.commit()

    class Orchestrator:
        def process_event(self, event):
            assert event.type == "low_stock"
            return AgentAction(agent="inventory", intent=Intent.stock_query, product_id="sku",
                               response_text="urgent", escalate=True, escalation_reason="restock")
    app = SimpleNamespace(state=SimpleNamespace(orchestrator=Orchestrator()))
    assert run_outbox_batch(app, limit=1) == 1
    with worker_db() as db:
        alert = db.query(InventoryAlertORM).filter_by(id=alert_id).one()
        assert alert.dispatched_at is not None
        escalation = db.query(WebhookOutboxORM).filter_by(event_key=f"inventory-escalation:{alert_id}").one()
        assert escalation.event_type == "seller_escalation"
        assert json.loads(escalation.payload)["reason"] == "restock"
