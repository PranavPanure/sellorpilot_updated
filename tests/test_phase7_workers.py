"""Outbox claim, retry, escalation, and inventory event worker tests."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.schemas import AgentAction, IncomingMessage, Intent
from core.time import utcnow
from db.base import Base
from db.agent_models import WebhookOutboxORM
from db.conversation_models import ConversationORM, MessageORM, OrderORM
from db.inventory_models import InventoryAlertORM
from db.tenant_scope import current_tenant_id


@pytest.fixture
def worker_db(monkeypatch, tmp_path):
    import db.agent_models  # noqa: F401
    import db.inventory_models  # noqa: F401
    import db.conversation_models  # noqa: F401

    engine = create_engine(
        f"sqlite:///{tmp_path / 'worker.db'}",
        connect_args={"check_same_thread": False},
    )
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
        db.add(
            WebhookOutboxORM(
                tenant_id="default",
                event_key=key,
                event_type=event_type,
                payload=json.dumps(payload),
                status="pending",
                available_at=utcnow(),
            )
        )
        db.commit()


def test_outbox_dispatches_escalations_unknown_events_and_retries(worker_db, monkeypatch):
    from api.meta_worker import run_outbox_batch

    _add_event(
        worker_db, "seller_escalation", {"conversation_id": None, "reason": "Review"}, "notify-1"
    )
    _add_event(worker_db, "future-event", {}, "unknown-1")
    sent = []
    monkeypatch.setattr(
        "api.meta_worker.send_seller_notification", lambda **kwargs: sent.append(kwargs) or True
    )
    assert run_outbox_batch(SimpleNamespace(state=SimpleNamespace()), limit=2) == 2
    with worker_db() as db:
        rows = {row.event_key: row for row in db.query(WebhookOutboxORM).all()}
        assert rows["notify-1"].status == "processed"
        assert rows["unknown-1"].status == "skipped"
    assert sent[0]["message"] and sent[0]["conversation_id"] is None

    _add_event(
        worker_db, "seller_escalation", {"conversation_id": 3, "reason": "Retry"}, "notify-fail"
    )

    def fail(**kwargs):
        raise RuntimeError("SMTP offline")

    monkeypatch.setattr("api.meta_worker.send_seller_notification", fail)
    assert run_outbox_batch(SimpleNamespace(state=SimpleNamespace()), limit=1) == 0
    with worker_db() as db:
        retry = db.query(WebhookOutboxORM).filter_by(event_key="notify-fail").one()
        assert retry.status == "pending" and retry.last_error == "RuntimeError"
        assert retry.attempts == 1 and retry.claimed_at is None


def test_inventory_outbox_dispatch_marks_alert_and_queues_escalation(worker_db):
    from api.meta_worker import run_outbox_batch

    with worker_db() as db:
        alert = InventoryAlertORM(
            tenant_id="default", product_id="sku", type="low_stock", message="Low", resolved=False
        )
        db.add(alert)
        db.flush()
        alert_id = alert.id
        db.add(
            WebhookOutboxORM(
                tenant_id="default",
                event_key="inventory-1",
                event_type="inventory_alert",
                payload=json.dumps({"alert_id": alert_id, "product_id": "sku"}),
                status="pending",
                available_at=utcnow(),
            )
        )
        db.commit()

    class Orchestrator:
        def process_event(self, event):
            assert event.type == "low_stock"
            return AgentAction(
                agent="inventory",
                intent=Intent.stock_query,
                product_id="sku",
                response_text="urgent",
                escalate=True,
                escalation_reason="restock",
            )

    app = SimpleNamespace(state=SimpleNamespace(orchestrator=Orchestrator()))
    assert run_outbox_batch(app, limit=1) == 1
    with worker_db() as db:
        alert = db.query(InventoryAlertORM).filter_by(id=alert_id).one()
        assert alert.dispatched_at is not None
        escalation = (
            db.query(WebhookOutboxORM).filter_by(event_key=f"inventory-escalation:{alert_id}").one()
        )
        assert escalation.event_type == "seller_escalation"
        assert json.loads(escalation.payload)["reason"] == "restock"


def test_meta_outbox_completes_checkout_with_simple_namespace_app(worker_db, monkeypatch):
    from agents.content.agent import ContentAgent
    from api.meta_worker import run_outbox_batch
    from core.schemas import Product, StockStatus

    monkeypatch.setattr("db.base.SessionLocal", worker_db)
    monkeypatch.setattr(
        "api.routes_chat.consume_conversation_budget", lambda *args, **kwargs: (True, None)
    )
    monkeypatch.setattr("api.routes_chat.consume_llm_budget", lambda *args, **kwargs: True)
    monkeypatch.setattr("api.routes_chat.notify_new_escalation", lambda **kwargs: False)
    sent = []
    monkeypatch.setattr(
        "core.channels.MetaChannel.send_text",
        lambda self, customer_id, text: (
            sent.append((customer_id, text)) or {"messages": [{"id": "provider-1"}]}
        ),
    )
    with worker_db() as db:
        message = IncomingMessage(
            message_id="worker-checkout-message",
            customer_id="worker-customer",
            channel="whatsapp",
            text="Complete my order",
        )
        db.add(
            WebhookOutboxORM(
                tenant_id="default",
                event_key="worker-checkout-event",
                event_type="meta_message",
                payload=message.model_dump_json(),
                status="pending",
                available_at=utcnow(),
            )
        )
        db.commit()

    class WorkerInventory:
        product = Product(
            id="worker-product",
            name="Worker Checkout Product",
            price=25,
            category="apparel",
            material="cotton",
            description="A test product",
        )
        quantity = 4

        def find_products(self, query):
            return [self.product] if query in {self.product.id, self.product.name} else []

        def find_variants(self, product_id):
            return []

        def get_stock(self, product_id, **kwargs):
            return StockStatus(
                product_id=product_id,
                quantity=self.quantity,
                in_stock=self.quantity > 0,
                low_stock=False,
                posted_on_instagram=False,
            )

        def reserve(self, product_id, quantity, **kwargs):
            self.quantity -= quantity
            return True

        def adjust_stock(self, *args, **kwargs):
            return True

    inventory = WorkerInventory()

    def resolve_inventory(tenant_id, **kwargs):
        assert tenant_id == "default"
        assert kwargs["db"] is not None
        return inventory

    monkeypatch.setattr(
        "agents.inventory.factory.get_inventory_service_for_tenant",
        resolve_inventory,
    )

    class CheckoutOrchestrator:
        def process_event(self, event):
            assert event.type == "new_dm"
            return AgentAction(
                intent=Intent.order_request,
                product_id="worker-product",
                response_text="Order reserved.",
                conversation_state={
                    "checkout_step": "ready_to_create_order",
                    "checkout_name": "Asha",
                    "checkout_phone": "9876543210",
                    "checkout_address": "1 Test Street",
                    "checkout_pin": "123456",
                    "active_product_id": "worker-product",
                },
            )

    app = SimpleNamespace(
        state=SimpleNamespace(
            inventory_service=inventory,
            content_service=ContentAgent(),
            orchestrator=CheckoutOrchestrator(),
        )
    )
    assert run_outbox_batch(app, limit=1) == 1
    with worker_db() as db:
        order = db.query(OrderORM).filter_by(customer_id="worker-customer").one()
        assert order.product_id == "worker-product"
        assert order.status == "awaiting_payment"
        assert db.query(MessageORM).filter_by(sender="agent").one().delivery_status == "sent"
    assert sent and sent[0][0] == "worker-customer"
    assert inventory.quantity == 3


def test_meta_outbox_does_not_send_already_delivered_reply(worker_db, monkeypatch):
    from api.meta_worker import _process_meta_message

    with worker_db() as db:
        conversation = ConversationORM(
            customer_id="duplicate-customer",
            channel="whatsapp",
            resolved_at=None,
        )
        db.add(conversation)
        db.flush()
        db.add(
            MessageORM(
                conversation_id=conversation.id,
                message_id="duplicate-reply",
                sender="agent",
                text="Already delivered",
                delivery_status="pending",
            )
        )
        db.commit()
        conversation_id = conversation.id

        calls = []
        statuses = iter(("success", "already_processed"))

        def duplicate_result(*args, **kwargs):
            status = next(statuses)
            result = {
                "status": status,
                "conversation_id": conversation_id,
                "reply_message_id": "duplicate-reply",
            }
            if status == "already_processed":
                result["delivery_status"] = "sent"
            return result

        monkeypatch.setattr(
            "api.meta_worker.process_incoming_message",
            duplicate_result,
        )
        monkeypatch.setattr(
            "api.routes_chat.process_incoming_message",
            lambda *args, **kwargs: {
                "status": next(statuses),
                "conversation_id": conversation_id,
                "reply_message_id": "duplicate-reply",
            },
        )
        monkeypatch.setattr(
            "core.channels.MetaChannel.send_text",
            lambda *args, **kwargs: calls.append(args) or {"messages": []},
        )
        event = WebhookOutboxORM(
            event_type="meta_message",
            payload=IncomingMessage(
                message_id="duplicate-provider-id",
                customer_id="duplicate-customer",
                channel="whatsapp",
                text="Hello",
            ).model_dump_json(),
        )
        from core.tenants import activate_tenant

        with activate_tenant(db, "default"):
            _process_meta_message(SimpleNamespace(state=SimpleNamespace()), event, db)
            _process_meta_message(SimpleNamespace(state=SimpleNamespace()), event, db)
        assert len(calls) == 1
