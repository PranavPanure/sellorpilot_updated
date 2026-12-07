"""Additional offline coverage for deterministic services and operational branches."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.config import settings
from core.schemas import Event, Product, StockStatus
from core.tenants import current_tenant_settings
from db.base import Base


def test_inventory_agent_classifies_low_stock_and_missing_sku():
    from agents.inventory.agent import InventoryAgent

    class Service:
        def get_stock(self, product_id):
            if product_id == "missing":
                return None
            return StockStatus(
                product_id=product_id,
                quantity=1,
                in_stock=True,
                low_stock=True,
                posted_on_instagram=True,
            )

        def get_alerts(self):
            return []

        def find_products(self, query):
            return []

        def reserve(self, product_id, qty):
            return qty == 1

    agent = InventoryAgent(Service())
    assert agent.check_low_stock("sku") and not agent.check_low_stock("missing")
    assert agent.check_posted_but_unavailable("sku") is False
    assert agent.handle_event(Event(type="low_stock", payload={})).escalate
    assert agent.handle_event(Event(type="low_stock", payload={"product_id": "missing"})).escalate
    assert agent.handle_event(Event(type="low_stock", payload={"product_id": "sku"})).escalate
    assert agent.handle_event(Event(type="new_dm", payload={"product_id": "sku"})).escalate is False


def test_analytics_overview_uses_scoped_database_counts():
    import db.conversation_models  # noqa: F401
    import db.inventory_models  # noqa: F401
    from api.routes_analytics import analytics_overview
    from db.conversation_models import ConversationORM, MessageORM, OrderORM
    from db.inventory_models import InventoryItemORM, ProductORM
    from db.tenant_scope import current_tenant_id

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    token = current_tenant_id.set("analytics-tenant")
    try:
        with Session(engine) as db:
            conversation = ConversationORM(customer_id="web-customer", channel="website")
            db.add(conversation)
            db.flush()
            db.add_all(
                [
                    MessageORM(
                        conversation_id=conversation.id,
                        message_id="received",
                        sender="customer",
                        text="Hi",
                    ),
                    MessageORM(
                        conversation_id=conversation.id,
                        message_id="answered",
                        sender="agent",
                        text="Hello",
                    ),
                    ProductORM(
                        id="analytics-sku",
                        name="Product",
                        price=25,
                        category="x",
                        material="y",
                        description="z",
                    ),
                    InventoryItemORM(product_id="analytics-sku", quantity=1, low_stock_threshold=3),
                    OrderORM(
                        order_id="analytics-order",
                        customer_id="web-customer",
                        customer_id_hash=conversation.customer_id_hash,
                        product_id="analytics-sku",
                        product_name="Product",
                        quantity=2,
                        unit_price=25,
                        status="paid",
                    ),
                ]
            )
            db.commit()
            result = analytics_overview({}, db)
            assert result["messages_received"] == 1
            assert result["messages_handled"] == 1
            assert result["low_stock_items"] == 1
            assert result["revenue_from_dms"] == 50
    finally:
        current_tenant_id.reset(token)
        engine.dispose()


def test_seller_notification_uses_smtp_and_optional_whatsapp(monkeypatch):
    from core.notifications import send_seller_notification

    sent = []

    class SMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def starttls(self):
            pass

        def login(self, *args):
            sent.append(("login", args))

        def send_message(self, message):
            sent.append(("email", message["To"], message.get_content()))

    monkeypatch.setattr("core.notifications.smtplib.SMTP", SMTP)
    monkeypatch.setattr(
        "core.notifications.meta_cloud.send_whatsapp_template",
        lambda number, text: sent.append(("wa", number, text)),
    )
    token = current_tenant_settings.set(
        {
            "SELLER_ALERT_EMAIL": "seller@example.test",
            "SMTP_HOST": "mail.test",
            "SMTP_FROM_EMAIL": "alerts@example.test",
            "SMTP_USERNAME": "sender",
            "SMTP_PASSWORD": "password",
            "SELLER_WHATSAPP_NUMBER": "919999999999",
        }
    )
    try:
        assert send_seller_notification(
            subject="Needs attention", message="Please review", conversation_id=42
        )
        assert any(item[0] == "email" and "conversation=42" in item[2] for item in sent)
        assert any(item[0] == "wa" for item in sent)
    finally:
        current_tenant_settings.reset(token)


def test_seller_notification_skips_when_no_delivery_channel(monkeypatch):
    from core.notifications import send_seller_notification

    token = current_tenant_settings.set({})
    try:
        assert send_seller_notification(subject="Subject", message="Body") is False
    finally:
        current_tenant_settings.reset(token)


def test_seller_notification_can_deliver_to_linked_telegram_chat(monkeypatch):
    from core.notifications import send_seller_notification

    sent = []

    class Telegram:
        def send_text(self, chat_id, text):
            sent.append((chat_id, text))
            return {"ok": True}

    monkeypatch.setattr("core.channels.get_channel", lambda name: Telegram())
    token = current_tenant_settings.set(
        {
            "TELEGRAM_BOT_TOKEN": "123456:secret-token",
            "SELLER_TELEGRAM_CHAT_ID": "998877",
        }
    )
    try:
        assert send_seller_notification(
            subject="Needs attention", message="Review this chat", conversation_id=42
        )
        assert sent and sent[0][0] == "998877"
        assert "Needs attention" in sent[0][1]
        assert "conversation=42" in sent[0][1]
    finally:
        current_tenant_settings.reset(token)


def test_claude_structured_text_fixture_and_fail_closed_paths(monkeypatch):
    from core.llm import ClaudeClient, LLMUnavailableError
    from core.schemas import CommerceDecision

    monkeypatch.setattr(settings, "LLM_PROVIDER", "anthropic")
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "USE_MOCKS", True)
    client = ClaudeClient(api_key="test")
    captured = []

    class Messages:
        def create(self, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(
                content=[
                    SimpleNamespace(
                        type="text",
                        text=json.dumps(
                            {
                                "intent": "catalog",
                                "product_id": "sku",
                                "quantity": 1,
                                "confidence": 0.9,
                            }
                        ),
                    )
                ],
                usage=SimpleNamespace(input_tokens=12, output_tokens=8),
            )

    client._client = SimpleNamespace(messages=Messages())
    monkeypatch.setattr(client, "_record_call", lambda *args, **kwargs: None)
    result = client.generate_structured_output("classify", CommerceDecision, "instructions")
    assert result.intent == "catalog"
    assert captured[0]["system"] == "instructions"

    broken = ClaudeClient(api_key="test")
    broken._client = SimpleNamespace(
        messages=SimpleNamespace(create=lambda **kwargs: SimpleNamespace(content=[]))
    )
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "USE_MOCKS", False)
    with pytest.raises(LLMUnavailableError):
        broken.generate_structured_output("classify", CommerceDecision)

    unavailable = ClaudeClient(api_key="")
    with pytest.raises(LLMUnavailableError):
        unavailable.generate_structured_output("classify", CommerceDecision)


def test_content_caption_grounding_accepts_verified_facts_and_rejects_injection():
    from agents.content.agent import ContentAgent
    from core.schemas import CaptionResult

    product = Product(
        id="sku",
        name="Stoneware Planter",
        price=1200,
        category="Home",
        material="ceramic",
        description="Hand finished planter",
    )
    safe = CaptionResult(
        caption="Stoneware Planter in ceramic. ₹1,200.", hashtags=[], voice_match_notes="ok"
    )
    malicious = CaptionResult(
        caption="Stoneware Planter, 90% off today.", hashtags=[], voice_match_notes="bad"
    )
    assert ContentAgent._caption_is_grounded(safe, product)
    assert not ContentAgent._caption_is_grounded(malicious, product)
