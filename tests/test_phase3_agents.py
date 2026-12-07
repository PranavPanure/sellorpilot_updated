"""Phase 3 agent, webhook worker, catalog sync, and compliance regressions."""

from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from agents.commerce.agent import ConversationalCommerceAgent
from agents.inventory.service import SQLiteInventoryService
from api.agent_scheduler import sync_instagram_media
from api.routes_chat import _send_channel_reply, process_incoming_message
from api.routes_meta import _apply_delivery_statuses
from core.config import settings
from core.meta import MetaCloudAPI
from core.schemas import CustomerFacingReply, IncomingMessage
from core.time import utcnow
from db.base import Base
from db.agent_models import WebhookOutboxORM
from db.conversation_models import ConversationORM, MessageORM, OrderORM
from db.inventory_models import InventoryAlertORM, InventoryItemORM, ProductORM
import db.agent_models  # noqa: F401
import db.conversation_models  # noqa: F401
import db.inventory_models  # noqa: F401


def _context():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    return engine, sessions


def test_low_stock_transition_queues_inventory_agent_event():
    engine, sessions = _context()
    with sessions() as db:
        db.add(
            ProductORM(
                id="SKU-101",
                name="Test product",
                price=10,
                category="Test",
                material="Cotton",
                description="Soft cotton",
            )
        )
        db.add(InventoryItemORM(product_id="SKU-101", quantity=3, low_stock_threshold=2))
        db.commit()
    service = SQLiteInventoryService(sessions)
    assert service.reserve("SKU-101", 1)
    with sessions() as db:
        alert = db.query(InventoryAlertORM).one()
        event = db.query(WebhookOutboxORM).filter_by(event_type="inventory_alert").one()
        assert alert.type == "low_stock" and alert.dispatched_at is not None
        assert '"product_id":"SKU-101"' in event.payload
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_instagram_sku_hashtag_maps_posted_state_and_out_of_stock_alert():
    engine, sessions = _context()
    with sessions() as db:
        db.add(
            ProductORM(
                id="summer-top-101",
                name="Summer top",
                price=20,
                category="Apparel",
                material="Cotton",
                description="Cotton top",
            )
        )
        db.add(InventoryItemORM(product_id="summer-top-101", quantity=0, low_stock_threshold=2))
        db.commit()
    matched = sync_instagram_media(
        [{"caption": "New drop #SUMMERTOP101"}], session_factory=sessions
    )
    with sessions() as db:
        stock = db.query(InventoryItemORM).one()
        alert = db.query(InventoryAlertORM).one()
        assert matched == 1 and stock.posted_on_instagram
        assert alert.type == "posted_but_out_of_stock"
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_delivery_status_webhook_updates_meta_provider_message():
    engine, sessions = _context()
    with sessions() as db:
        conversation = ConversationORM(customer_id="customer", channel="whatsapp")
        db.add(conversation)
        db.flush()
        db.add(
            MessageORM(
                conversation_id=conversation.id,
                message_id="reply-1",
                sender="agent",
                text="Hello",
                provider_message_id="wamid.provider.1",
                delivery_status="sent",
            )
        )
        db.commit()
        updated = _apply_delivery_statuses(
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "statuses": [{"id": "wamid.provider.1", "status": "delivered"}]
                                }
                            }
                        ]
                    }
                ]
            },
            db,
        )
        assert updated == 1
        assert (
            db.query(MessageORM).filter_by(message_id="reply-1").one().delivery_status
            == "delivered"
        )
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_meta_normalizes_media_and_worker_message_for_escalation():
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "id": "wamid.media",
                                    "from": "12345",
                                    "type": "image",
                                    "image": {"id": "media-1"},
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    [message] = MetaCloudAPI.incoming_messages(payload)
    assert message.has_media
    assert "media attachment" in message.text.lower()


def test_order_tracking_answers_only_for_the_owning_customer():
    engine, sessions = _context()
    with sessions() as db:
        db.add(
            ProductORM(
                id="track-sku",
                name="Tracked item",
                price=20,
                category="Test",
                material="Cotton",
                description="Test item",
            )
        )
        db.add(InventoryItemORM(product_id="track-sku", quantity=4, low_stock_threshold=1))
        db.add(ConversationORM(customer_id="customer-a", channel="whatsapp"))
        db.add(
            OrderORM(
                order_id="SP-260101-ABC123",
                customer_id="customer-a",
                product_id="track-sku",
                product_name="Tracked item",
                quantity=1,
                unit_price=20,
                status="courier_assigned",
                awb_code="AWB-123",
                tracking_url="https://track.example/AWB-123",
            )
        )
        db.commit()
        service = SQLiteInventoryService(sessions)
        fake_app = SimpleNamespace(
            state=SimpleNamespace(inventory_service=service, orchestrator=None)
        )

        def request_for(customer_id):
            return Request(
                {
                    "type": "http",
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "https",
                    "path": "/webhooks/meta",
                    "raw_path": b"/webhooks/meta",
                    "query_string": b"",
                    "headers": [],
                    "server": ("test", 443),
                    "client": ("test", 1),
                    "app": fake_app,
                }
            )

        owned = process_incoming_message(
            IncomingMessage(
                message_id="track-own",
                customer_id="customer-a",
                channel="whatsapp",
                text="Where is order SP-260101-ABC123?",
            ),
            request_for("customer-a"),
            db,
        )
        assert owned["action"]["response_text"].startswith(
            "Order SP-260101-ABC123 is courier assigned"
        )
        assert "https://track.example/AWB-123" in owned["action"]["response_text"]
        unowned = process_incoming_message(
            IncomingMessage(
                message_id="track-other",
                customer_id="customer-b",
                channel="whatsapp",
                text="Where is order SP-260101-ABC123?",
            ),
            request_for("customer-b"),
            db,
        )
        assert "https://track.example" not in unowned["action"]["response_text"]
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_whatsapp_optout_stops_future_agent_replies():
    engine, sessions = _context()
    with sessions() as db:
        conversation = ConversationORM(customer_id="wa-customer", channel="whatsapp")
        db.add(conversation)
        db.commit()
        fake_app = SimpleNamespace(
            state=SimpleNamespace(
                inventory_service=SQLiteInventoryService(sessions), orchestrator=None
            )
        )
        request = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": "/webhooks/meta",
                "raw_path": b"/webhooks/meta",
                "query_string": b"",
                "headers": [],
                "server": ("test", 443),
                "client": ("test", 1),
                "app": fake_app,
            }
        )
        first = process_incoming_message(
            IncomingMessage(
                message_id="stop-1", customer_id="wa-customer", channel="whatsapp", text="STOP"
            ),
            request,
            db,
        )
        second = process_incoming_message(
            IncomingMessage(
                message_id="after-stop", customer_id="wa-customer", channel="whatsapp", text="Hello"
            ),
            request,
            db,
        )
        assert first["opted_out"] and second["opted_out"]
        assert db.query(ConversationORM).filter_by(id=conversation.id).one().opted_out
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_new_escalation_reopens_resolved_attention_thread():
    engine, sessions = _context()
    with sessions() as db:
        conversation = ConversationORM(
            customer_id="wa-customer", channel="whatsapp", resolved_at=utcnow()
        )
        db.add(conversation)
        db.commit()
        fake_app = SimpleNamespace(
            state=SimpleNamespace(
                inventory_service=SQLiteInventoryService(sessions), orchestrator=None
            )
        )
        request = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": "/webhooks/meta",
                "raw_path": b"/webhooks/meta",
                "query_string": b"",
                "headers": [],
                "server": ("test", 443),
                "client": ("test", 1),
                "app": fake_app,
            }
        )
        result = process_incoming_message(
            IncomingMessage(
                message_id="unknown-order",
                customer_id="wa-customer",
                channel="whatsapp",
                text="Track SP-UNKNOWN-0001",
            ),
            request,
            db,
        )
        assert result["action"]["escalate"]
        assert db.query(ConversationORM).filter_by(id=conversation.id).one().resolved_at is None
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_commerce_fact_guard_rejects_new_numbers_and_claims():
    facts = {
        "product_name": "Cotton shirt",
        "catalog_product_names": ["Cotton shirt"],
        "catalog_categories": ["Shirts"],
        "price": 100,
        "quantity": 2,
        "description": "Soft cotton shirt",
        "material": "Cotton",
    }
    assert not ConversationalCommerceAgent._reply_is_grounded(
        "This shirt costs ₹999", facts, "Cotton shirt costs ₹100"
    )
    assert not ConversationalCommerceAgent._reply_is_grounded(
        "This shirt is waterproof", facts, "Soft cotton shirt"
    )
    assert ConversationalCommerceAgent._reply_is_grounded(
        "The cotton shirt is a lovely choice", facts, "Soft cotton shirt"
    )
    assert not ConversationalCommerceAgent._reply_is_grounded(
        "The Golden Shirt is in stock", facts, "Soft cotton shirt"
    )
    assert ConversationalCommerceAgent._reply_is_grounded(
        "Cotton shirt costs ₹100", facts, "Cotton shirt costs ₹100"
    )


def test_whatsapp_outside_service_window_uses_approved_template(monkeypatch):
    from core.meta import meta_cloud

    conversation = ConversationORM(
        customer_id="12345",
        channel="whatsapp",
        last_customer_message_at=utcnow() - timedelta(hours=25),
        opted_out=False,
    )
    calls = []
    monkeypatch.setattr(
        meta_cloud,
        "send_whatsapp_template",
        lambda customer, text: calls.append((customer, text)) or {"messages": []},
    )
    _send_channel_reply(conversation, "Your order update is ready.")
    assert calls == [("12345", "Your order update is ready.")]


def test_llm_usage_is_logged_with_tokens_latency_model_and_cost(tmp_path, monkeypatch):
    from core.llm import ClaudeClient
    from db.agent_models import LLMCallORM

    monkeypatch.setattr(settings, "LLM_PROVIDER", "anthropic")
    engine = create_engine(f"sqlite:///{tmp_path / 'llm-observability.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("core.llm.SessionLocal", sessions)
    monkeypatch.setattr(settings, "LLM_INPUT_COST_PER_MILLION", 3.0)
    monkeypatch.setattr(settings, "LLM_OUTPUT_COST_PER_MILLION", 15.0)

    class FakeMessages:
        def create(self, **kwargs):
            tool = kwargs["tools"][0]["name"]
            return SimpleNamespace(
                content=[
                    SimpleNamespace(
                        type="tool_use", name=tool, input={"response_text": "Hello there."}
                    )
                ],
                usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
            )

    client = ClaudeClient(api_key="fake-key", model="commerce-test-model")
    client._client = SimpleNamespace(messages=FakeMessages())
    result = client.generate_structured_output("facts", CustomerFacingReply)
    assert result.response_text == "Hello there."
    with sessions() as db:
        call = db.query(LLMCallORM).one()
        assert call.agent == "commerce" and call.model == "commerce-test-model"
        assert call.input_tokens == 1000 and call.output_tokens == 200
        assert call.cost == 0.006
        assert call.latency_ms >= 0 and call.outcome == "success"
    Base.metadata.drop_all(engine)
    engine.dispose()
