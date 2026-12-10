"""Tests for pluggable Channel interface and Telegram adapter:
- Webhook authentication failure on missing or invalid secret token
- Tenant-scoped update_id deduplication
- Long message splitting exceeding 4096 characters
- Callback query flow updating checkout steps directly without LLM
- Strict tenant isolation for tokens, secrets, updates, and chats
- Ignoring group chats
- Product deep linking via /start <product_id>
- Pluggable channel polymorphism (Meta, Website, Telegram)
- Rate limiting and backoff retry handling
- Seller inbox replies sent through the Telegram bot
"""

import json
from datetime import timedelta
from unittest.mock import MagicMock

import httpx
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from api.main import app
from api.routes_chat import SellerReplyPayload, send_seller_reply
from core.channels import (
    Channel,
    TelegramProviderError,
    MetaChannel,
    TelegramChannel,
    WebsiteChannel,
    get_channel,
    split_telegram_message,
)
from core.config import settings
from core.schemas import IncomingMessage
from core.tenants import activate_tenant, decrypt_tenant_settings, encrypt_tenant_settings, hash_api_key
from core.time import utcnow
from db.agent_models import WebhookOutboxORM
from db.base import Base, get_db
from db.conversation_models import ConversationORM, MessageORM
from db.inventory_models import InventoryItemORM, ProductORM
from db.pii import customer_lookup_hash
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id


@pytest.fixture
def test_env(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "TENANT_ENCRYPTION_KEY", "u-f8T9Y8eO6_j_j_9J_e9O_j_j_9J_e9O_j_j_9J_e8=")
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEY", "u-f8T9Y8eO6_j_j_9J_e9O_j_j_9J_e9O_j_j_9J_e8=")
    monkeypatch.setattr(settings, "API_BASE_URL", "http://localhost:8000")

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)

    def override_get_db():
        db = Session(engine)
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    token = current_tenant_id.set("tenant-alpha")
    db = Session(engine)
    try:
        # Create Tenant Alpha
        settings_alpha = {
            "TELEGRAM_BOT_TOKEN": "111111:AAABBB-AlphaToken123456789",
            "TELEGRAM_BOT_USERNAME": "AlphaStoreBot",
            "TELEGRAM_SECRET_TOKEN": "secret_token_alpha_xyz_123",
            "STORE_NAME": "Alpha Store",
        }
        tenant_a = TenantORM(
            id="tenant-alpha",
            name="Alpha Store",
            slug="tenant-alpha",
            encrypted_settings=encrypt_tenant_settings(settings_alpha),
            api_key_hash=hash_api_key("alpha-test-key"),
        )

        # Create Tenant Beta
        settings_beta = {
            "TELEGRAM_BOT_TOKEN": "222222:AAABBB-BetaToken123456789",
            "TELEGRAM_BOT_USERNAME": "BetaStoreBot",
            "TELEGRAM_SECRET_TOKEN": "secret_token_beta_xyz_456",
            "STORE_NAME": "Beta Store",
        }
        tenant_b = TenantORM(
            id="tenant-beta",
            name="Beta Store",
            slug="tenant-beta",
            encrypted_settings=encrypt_tenant_settings(settings_beta),
        )
        db.add_all([tenant_a, tenant_b])

        # Create sample catalog products in Tenant Alpha
        product_ring = ProductORM(
            id="prod-ring-1",
            name="Silver Moon Ring",
            price=1200.0,
            category="Rings",
            material="Sterling Silver",
            description="Handmade sterling silver ring.",
            sizes=["6", "7", "8"],
            colors=["Silver"],
            is_active=True,
        )
        db.add(product_ring)
        db.flush()

        item_ring = InventoryItemORM(
            product_id=product_ring.id,
            quantity=10,
            low_stock_threshold=2,
            posted_on_instagram=False,
        )
        db.add(item_ring)
        db.commit()

        class MockOrchestrator:
            def process_event(self, event):
                from core.schemas import AgentAction, Intent
                return AgentAction(
                    agent="commerce",
                    intent=Intent.other,
                    response_text="Hello from Alpha Store! How can I help you?",
                    confidence=1.0,
                )

        prev_orchestrator = getattr(app.state, "orchestrator", None)
        app.state.orchestrator = MockOrchestrator()

        client = TestClient(app)
        yield {
            "client": client,
            "db": db,
            "tenant_a": tenant_a,
            "tenant_b": tenant_b,
            "product_ring": product_ring,
        }
    finally:
        app.state.orchestrator = prev_orchestrator
        db.close()
        current_tenant_id.reset(token)
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_telegram_channel_interface_polymorphism():
    """All channels implement the Channel protocol with accurate supports_buttons and window rules."""
    tg = get_channel("telegram")
    wa = get_channel("whatsapp")
    ig = get_channel("instagram")
    web = get_channel("website")

    assert isinstance(tg, Channel)
    assert isinstance(wa, Channel)
    assert isinstance(ig, Channel)
    assert isinstance(web, Channel)

    # Check button capabilities
    assert tg.supports_buttons is True
    assert wa.supports_buttons is False
    assert ig.supports_buttons is False
    assert web.supports_buttons is False

    # Check window rules
    conv_tg = ConversationORM(customer_id="12345", channel="telegram", created_at=utcnow() - timedelta(days=3))
    rules_tg = tg.reply_window_rules(conv_tg)
    assert rules_tg["can_reply"] is True
    assert rules_tg["is_open"] is True

    conv_wa_expired = ConversationORM(
        customer_id="919999999999",
        channel="whatsapp",
        last_customer_message_at=utcnow() - timedelta(hours=25),
    )
    rules_wa = wa.reply_window_rules(conv_wa_expired)
    assert rules_wa["can_reply"] is False
    assert rules_wa["is_open"] is False

    conv_web = ConversationORM(customer_id="web-123", channel="website")
    rules_web = web.reply_window_rules(conv_web)
    assert rules_web["can_reply"] is True


def test_telegram_webhook_auth_failure(test_env):
    """Requests with missing or invalid X-Telegram-Bot-Api-Secret-Token return 401."""
    client = test_env["client"]

    # 1. Missing header
    res1 = client.post(
        "/webhooks/telegram/tenant-alpha",
        json={"update_id": 1, "message": {"text": "hi"}},
    )
    assert res1.status_code == 401
    assert "Invalid Telegram secret token" in res1.json()["detail"]

    # 2. Invalid header
    res2 = client.post(
        "/webhooks/telegram/tenant-alpha",
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong_secret_token"},
        json={"update_id": 1, "message": {"text": "hi"}},
    )
    assert res2.status_code == 401

    # 3. Nonexistent tenant returns 404
    res3 = client.post(
        "/webhooks/telegram/nonexistent-store",
        headers={"X-Telegram-Bot-Api-Secret-Token": "any_secret"},
        json={"update_id": 1},
    )
    assert res3.status_code == 404


def test_telegram_duplicate_update_deduplication(test_env, monkeypatch):
    """Updates are deduplicated atomically by update_id scoped per tenant."""
    client = test_env["client"]
    db = test_env["db"]

    monkeypatch.setattr("core.channels.TelegramChannel.send_buttons", lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr("core.channels.TelegramChannel.send_text", lambda *args, **kwargs: {"ok": True})

    payload = {
        "update_id": 77701,
        "message": {
            "message_id": 10,
            "chat": {"id": 998877, "type": "private"},
            "text": "Hello there",
        },
    }

    # First request
    res1 = client.post(
        "/webhooks/telegram/tenant-alpha",
        headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"},
        json=payload,
    )
    assert res1.status_code == 200
    assert res1.json().get("duplicate") is not True

    # Check outbox key recorded
    with activate_tenant(db, "tenant-alpha"):
        outbox = db.query(WebhookOutboxORM).filter_by(event_key="telegram:tenant-alpha:77701").first()
        assert outbox is not None

    # Duplicate request with same update_id
    res2 = client.post(
        "/webhooks/telegram/tenant-alpha",
        headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"},
        json=payload,
    )
    assert res2.status_code == 200
    assert res2.json() == {"ok": True, "duplicate": True}


def test_telegram_long_message_split(monkeypatch):
    """Messages exceeding 4096 characters are split cleanly without truncating content."""
    tg = TelegramChannel()

    # Test chunking helper directly
    short_text = "Hello world"
    assert split_telegram_message(short_text) == ["Hello world"]

    # 10,000 character text with paragraph breaks
    para = "A" * 1500 + "\n\n"
    long_text = para * 6  # ~9000 characters
    chunks = split_telegram_message(long_text, limit=4096)

    assert len(chunks) >= 3
    for chunk in chunks:
        assert len(chunk) <= 4096

    # Verify content preserved
    reconstructed = "\n\n".join(chunks)
    assert len(reconstructed.replace("\n", "")) == len(long_text.replace("\n", ""))

    # Test send_text splits and sends all chunks
    mock_post = MagicMock(return_value={"ok": True})
    monkeypatch.setattr(tg, "_post", mock_post)

    tg.send_text("chat_12345", long_text)
    assert mock_post.call_count == len(chunks)
    sent_texts = [call[0][1]["text"] for call in mock_post.call_args_list]
    for st in sent_texts:
        assert len(st) <= 4096


def test_telegram_callback_flow_for_checkout_steps(test_env, monkeypatch):
    """Inline button clicks (callback_query) update conversation state directly without LLM."""
    client = test_env["client"]
    db = test_env["db"]

    answered_queries = []
    sent_messages = []

    def mock_answer(cq_id, text=None):
        answered_queries.append(cq_id)
        return {"ok": True}

    def mock_send_buttons(chat_id, text, buttons):
        sent_messages.append({"chat_id": chat_id, "text": text, "buttons": buttons})
        return {"ok": True}

    def mock_send_text(chat_id, text):
        sent_messages.append({"chat_id": chat_id, "text": text, "buttons": []})
        return {"ok": True}

    monkeypatch.setattr("core.channels.TelegramChannel.answer_callback_query", lambda s, cq_id, text=None: mock_answer(cq_id, text))
    monkeypatch.setattr("core.channels.TelegramChannel.send_buttons", lambda s, chat_id, text, buttons: mock_send_buttons(chat_id, text, buttons))
    monkeypatch.setattr("core.channels.TelegramChannel.send_text", lambda s, chat_id, text: mock_send_text(chat_id, text))

    headers = {"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"}
    chat_id = 91827364

    # 1. Step 1: User selects size via callback
    cq_size_payload = {
        "update_id": 80001,
        "callback_query": {
            "id": "cq_size_1",
            "from": {"id": chat_id, "is_bot": False, "first_name": "Rohan"},
            "message": {"message_id": 50, "chat": {"id": chat_id, "type": "private"}},
            "data": "size:7",
        },
    }
    res_size = client.post("/webhooks/telegram/tenant-alpha", headers=headers, json=cq_size_payload)
    assert res_size.status_code == 200
    assert "cq_size_1" in answered_queries
    assert "size 7" in sent_messages[-1]["text"].lower()

    # Check conversation state in database
    with activate_tenant(db, "tenant-alpha"):
        c_hash = customer_lookup_hash(str(chat_id), "tenant-alpha")
        conv = db.query(ConversationORM).filter_by(customer_id_hash=c_hash, channel="telegram").first()
        assert conv is not None
        assert conv.state["size"] == "7"
        assert conv.state["pending_question"] == "confirm_order"

    # 2. Step 2: User clicks "Confirm order"
    cq_confirm_payload = {
        "update_id": 80002,
        "callback_query": {
            "id": "cq_confirm_2",
            "from": {"id": chat_id, "is_bot": False, "first_name": "Rohan"},
            "message": {"message_id": 51, "chat": {"id": chat_id, "type": "private"}},
            "data": "confirm_order",
        },
    }
    res_confirm = client.post("/webhooks/telegram/tenant-alpha", headers=headers, json=cq_confirm_payload)
    assert res_confirm.status_code == 200
    assert "cq_confirm_2" in answered_queries
    assert "full name" in sent_messages[-1]["text"].lower()

    with activate_tenant(db, "tenant-alpha"):
        db.refresh(conv)
        assert conv.state["checkout_step"] == "need_name"
        assert conv.state["pending_question"] == "checkout_name"

    # 3. Step 3: User clicks "Talk to a person"
    cq_human_payload = {
        "update_id": 80003,
        "callback_query": {
            "id": "cq_human_3",
            "from": {"id": chat_id, "is_bot": False, "first_name": "Rohan"},
            "message": {"message_id": 52, "chat": {"id": chat_id, "type": "private"}},
            "data": "escalate_human",
        },
    }
    res_human = client.post("/webhooks/telegram/tenant-alpha", headers=headers, json=cq_human_payload)
    assert res_human.status_code == 200
    assert "cq_human_3" in answered_queries
    assert "flagged this conversation" in sent_messages[-1]["text"].lower()

    with activate_tenant(db, "tenant-alpha"):
        db.refresh(conv)
        assert conv.escalated_at is not None
        assert "human" in conv.escalation_reason.lower()


def test_telegram_tenant_isolation(test_env):
    """Bot tokens, webhook secrets, update deduplication, and conversations are tenant-scoped."""
    client = test_env["client"]
    db = test_env["db"]

    # 1. Update intended for Tenant Alpha rejected by Tenant Beta because secret does not match
    res_cross = client.post(
        "/webhooks/telegram/tenant-beta",
        headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"},
        json={"update_id": 99001, "message": {"text": "hi"}},
    )
    assert res_cross.status_code == 401

    # 2. Update_id deduplication is scoped per tenant
    # Same update_id = 12345 in Tenant Alpha
    res_alpha = client.post(
        "/webhooks/telegram/tenant-alpha",
        headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"},
        json={
            "update_id": 12345,
            "message": {"message_id": 1, "chat": {"id": 111, "type": "private"}, "text": "Hi Alpha"},
        },
    )
    assert res_alpha.status_code == 200
    assert res_alpha.json().get("duplicate") is not True

    # Same update_id = 12345 in Tenant Beta is NOT blocked by Tenant Alpha
    res_beta = client.post(
        "/webhooks/telegram/tenant-beta",
        headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_beta_xyz_456"},
        json={
            "update_id": 12345,
            "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}, "text": "Hi Beta"},
        },
    )
    assert res_beta.status_code == 200
    assert res_beta.json().get("duplicate") is not True

    # Verify outbox records have distinct tenant prefixes
    with activate_tenant(db, "tenant-alpha"):
        out_a = db.query(WebhookOutboxORM).filter_by(event_key="telegram:tenant-alpha:12345").first()
        assert out_a is not None

    with activate_tenant(db, "tenant-beta"):
        out_b = db.query(WebhookOutboxORM).filter_by(event_key="telegram:tenant-beta:12345").first()
        assert out_b is not None


def test_telegram_group_chat_ignored(test_env):
    """Messages from group or supergroup chats are ignored."""
    client = test_env["client"]
    headers = {"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"}

    res = client.post(
        "/webhooks/telegram/tenant-alpha",
        headers=headers,
        json={
            "update_id": 66001,
            "message": {
                "message_id": 100,
                "chat": {"id": -100123456789, "type": "supergroup"},
                "text": "Hello in group",
            },
        },
    )
    assert res.status_code == 200
    assert res.json() == {"ok": True, "ignored": "group_chat"}


def test_telegram_deep_link_start_product(test_env, monkeypatch):
    """/start <product_id> opens on that catalog product with size and confirm buttons."""
    client = test_env["client"]
    sent_buttons = []

    def mock_send(chat_id, text, buttons):
        sent_buttons.append({"chat_id": chat_id, "text": text, "buttons": buttons})
        return {"ok": True}

    monkeypatch.setattr("core.channels.TelegramChannel.send_buttons", lambda s, chat_id, text, buttons: mock_send(chat_id, text, buttons))
    headers = {"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"}

    res = client.post(
        "/webhooks/telegram/tenant-alpha",
        headers=headers,
        json={
            "update_id": 70001,
            "message": {
                "message_id": 201,
                "chat": {"id": 883344, "type": "private"},
                "text": "/start prod-ring-1",
            },
        },
    )
    assert res.status_code == 200
    assert res.json().get("started_product") == "prod-ring-1"

    # Verify buttons sent
    assert len(sent_buttons) == 1
    buttons = sent_buttons[0]["buttons"]
    callbacks = [b["callback_data"] for b in buttons]

    assert "size:6" in callbacks
    assert "size:7" in callbacks
    assert "size:8" in callbacks
    assert "confirm_order" in callbacks
    assert "escalate_human" in callbacks


def test_telegram_rate_limiting_and_retry(monkeypatch):
    """Telegram 429 rate limit errors trigger backoff and retry."""
    tg = TelegramChannel()
    attempts = []

    def mock_post(url, json_body=None, timeout=None, **kwargs):
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            # First attempt returns 429
            req = httpx.Request("POST", url)
            resp = httpx.Response(
                status_code=429,
                request=req,
                json={"ok": False, "error_code": 429, "parameters": {"retry_after": 0}},
            )
            return resp
        # Second attempt succeeds
        req = httpx.Request("POST", url)
        return httpx.Response(status_code=200, request=req, json={"ok": True, "result": {"message_id": 555}})

    monkeypatch.setattr("httpx.post", mock_post)
    monkeypatch.setattr("core.channels.tenant_setting", lambda k: "dummy_token")

    result = tg._post("sendMessage", {"chat_id": "123", "text": "Retry test"}, retries=3)
    assert result.get("ok") is True
    assert len(attempts) == 2


def test_seller_reply_via_telegram(test_env, monkeypatch):
    """Seller replies from inbox are sent to the customer via the Telegram bot."""
    db = test_env["db"]
    sent_replies = []

    monkeypatch.setattr(
        "core.channels.TelegramChannel.send_text",
        lambda s, chat_id, text: sent_replies.append({"chat_id": chat_id, "text": text}) or {"ok": True},
    )

    with activate_tenant(db, "tenant-alpha"):
        conv = ConversationORM(
            customer_id="99881122",
            channel="telegram",
            created_at=utcnow() - timedelta(days=2),  # Past 24h, but Telegram has no 24h block
        )
        db.add(conv)
        db.commit()

        result = send_seller_reply(
            conversation_id=conv.id,
            payload=SellerReplyPayload(text="Hello from our customer support team!"),
            _seller=None,
            db=db,
        )

        assert result["status"] == "sent"
        assert len(sent_replies) == 1
        assert sent_replies[0]["chat_id"] == "99881122"
        assert sent_replies[0]["text"] == "Hello from our customer support team!"


def test_telegram_connect_flow(test_env, monkeypatch):
    """Validate seller's BotFather token with getMe, register per-tenant webhook, and store encrypted."""
    client = test_env["client"]
    db = test_env["db"]

    def mock_get(url, timeout=None):
        if "getMe" in str(url):
            return httpx.Response(
                status_code=200,
                json={
                    "ok": True,
                    "result": {
                        "id": 987654321,
                        "is_bot": True,
                        "first_name": "Alpha Bot",
                        "username": "AlphaStoreBot",
                    },
                },
            )
        return httpx.Response(status_code=404)

    def mock_post(url, json=None, timeout=None, **kwargs):
        if "setWebhook" in str(url):
            assert json["url"].endswith("/webhooks/telegram/tenant-alpha")
            assert len(json["secret_token"]) >= 32
            return httpx.Response(status_code=200, json={"ok": True, "result": True})
        return httpx.Response(status_code=404)

    monkeypatch.setattr("httpx.get", mock_get)
    monkeypatch.setattr("httpx.post", mock_post)

    # 1. Connect bot with valid token
    res = client.post(
        "/channels/telegram/connect",
        headers={"Authorization": "Bearer alpha-test-key", "X-Tenant-ID": "tenant-alpha"},
        json={"bot_token": "987654321:AAABBB-ValidTokenForAlphaStore"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "connected"
    assert data["bot_username"] == "AlphaStoreBot"
    assert data["bot_id"] == 987654321
    assert "tenant-alpha" in data["webhook_url"]

    # Verify settings are saved encrypted and contain the new token and secret
    tenant = db.query(TenantORM).filter_by(id="tenant-alpha").first()
    decrypted = decrypt_tenant_settings(tenant.encrypted_settings)
    assert decrypted["TELEGRAM_BOT_TOKEN"] == "987654321:AAABBB-ValidTokenForAlphaStore"
    assert decrypted["TELEGRAM_BOT_USERNAME"] == "AlphaStoreBot"
    assert len(decrypted["TELEGRAM_SECRET_TOKEN"]) >= 32

    # 2. Invalid token rejected
    monkeypatch.setattr("httpx.get", lambda url, timeout=None: httpx.Response(status_code=200, json={"ok": False, "description": "Unauthorized"}))
    res_bad = client.post(
        "/channels/telegram/connect",
        headers={"Authorization": "Bearer alpha-test-key", "X-Tenant-ID": "tenant-alpha"},
        json={"bot_token": "000000:InvalidToken"},
    )
    assert res_bad.status_code == 400
    assert "Invalid Telegram bot token" in res_bad.json()["detail"]


def test_telegram_status_and_disconnect(test_env, monkeypatch):
    """Check Telegram connection status and disconnect webhook cleanly."""
    client = test_env["client"]

    # Check status when connected
    res_status = client.get(
        "/channels/telegram/status",
        headers={"Authorization": "Bearer alpha-test-key", "X-Tenant-ID": "tenant-alpha"},
    )
    assert res_status.status_code == 200
    assert res_status.json()["connected"] is True
    assert res_status.json()["bot_username"] == "AlphaStoreBot"
    assert "tenant-alpha" in res_status.json()["webhook_url"]

    # Disconnect
    deleted_calls = []
    monkeypatch.setattr(
        "httpx.post",
        lambda url, timeout=None, **kwargs: deleted_calls.append(url) or httpx.Response(status_code=200, json={"ok": True}),
    )

    res_disc = client.delete(
        "/channels/telegram/disconnect",
        headers={"Authorization": "Bearer alpha-test-key", "X-Tenant-ID": "tenant-alpha"},
    )
    assert res_disc.status_code == 200
    assert res_disc.json()["disconnected"] is True
    assert any("deleteWebhook" in str(u) for u in deleted_calls)

    # Check status when disconnected
    res_status_after = client.get(
        "/channels/telegram/status",
        headers={"Authorization": "Bearer alpha-test-key", "X-Tenant-ID": "tenant-alpha"},
    )
    assert res_status_after.status_code == 200
    assert res_status_after.json()["connected"] is False
    assert res_status_after.json()["webhook_url"] is None


@pytest.mark.asyncio
async def test_channels_inbound_verification_and_parsing(monkeypatch):
    """Verify inbound verification and message parsing methods across channels."""
    from starlette.requests import Request
    from core.channels import register_channel

    # 1. TelegramChannel inbound verification
    tg = TelegramChannel()
    monkeypatch.setattr("core.channels.tenant_setting", lambda k: "secret_123" if k == "TELEGRAM_SECRET_TOKEN" else None)

    # Verified request
    scope_valid = {
        "type": "http",
        "headers": [(b"x-telegram-bot-api-secret-token", b"secret_123")],
    }
    req_valid = Request(scope_valid)
    assert await tg.verify_inbound(req_valid) is True

    # Bad token
    scope_bad = {
        "type": "http",
        "headers": [(b"x-telegram-bot-api-secret-token", b"wrong_secret")],
    }
    req_bad = Request(scope_bad)
    assert await tg.verify_inbound(req_bad) is False

    # 2. TelegramChannel parse_inbound private vs group
    async def make_req(payload_dict):
        body_bytes = json.dumps(payload_dict).encode("utf-8")
        async def receive():
            return {"type": "http.request", "body": body_bytes}
        return Request({"type": "http", "headers": []}, receive=receive)

    # Private chat parses to IncomingMessage
    private_req = await make_req({
        "message": {
            "message_id": 42,
            "chat": {"id": 1001, "type": "private"},
            "text": "Hello world",
        }
    })
    parsed = await tg.parse_inbound(private_req)
    assert len(parsed) == 1
    assert parsed[0].customer_id == "1001"
    assert parsed[0].text == "Hello world"
    assert parsed[0].channel == "telegram"

    # Group chat returns empty list
    group_req = await make_req({
        "message": {
            "message_id": 43,
            "chat": {"id": -1002, "type": "supergroup"},
            "text": "Hello group",
        }
    })
    parsed_group = await tg.parse_inbound(group_req)
    assert len(parsed_group) == 0

    # 3. MetaChannel & WebsiteChannel verification and parsing
    wa = MetaChannel("whatsapp")
    monkeypatch.setattr("core.meta.meta_cloud.verify_signature", lambda body, sig: True)
    monkeypatch.setattr("core.meta.meta_cloud.incoming_messages", lambda p: [
        IncomingMessage(message_id="wa-1", customer_id="123", channel="whatsapp", text="hi", timestamp=utcnow())
    ])
    meta_req = await make_req({"object": "whatsapp_business_account"})
    assert await wa.verify_inbound(meta_req) is True
    wa_msgs = await wa.parse_inbound(meta_req)
    assert len(wa_msgs) == 1
    assert wa_msgs[0].channel == "whatsapp"

    web = WebsiteChannel()
    web_req = await make_req({
        "message_id": "web-msg-1",
        "customer_id": "web-session-12345678901234567890123456789012",
        "channel": "website",
        "text": "hello site",
        "timestamp": utcnow().isoformat(),
    })
    assert await web.verify_inbound(web_req) is True
    web_msgs = await web.parse_inbound(web_req)
    assert len(web_msgs) == 1

    # Unknown channel lookup raises ValueError
    with pytest.raises(ValueError, match="No channel adapter registered"):
        get_channel("unregistered_channel")

    # Custom registration
    register_channel("custom_tg", tg)
    assert get_channel("custom_tg") is tg


def test_telegram_send_buttons_multi_chunk_and_callbacks(monkeypatch):
    """Test send_buttons chunking with inline keyboard and answer_callback_query."""
    tg = TelegramChannel()
    posted_payloads = []

    def mock_post(method, payload, retries=3):
        posted_payloads.append({"method": method, "payload": payload})
        return {"ok": True, "result": {"message_id": 101}}

    monkeypatch.setattr(tg, "_post", mock_post)

    # Long text exceeding 4096 characters with buttons
    long_text = "Catalog item details.\n" + ("A" * 3000) + "\n\n" + ("B" * 3000)
    buttons = [
        {"text": "Size 6", "callback_data": "size:6"},
        {"text": "Size 7", "callback_data": "size:7"},
        {"text": "Confirm", "callback_data": "confirm_order"},
    ]

    tg.send_buttons("12345", long_text, buttons)

    # First chunk has no keyboard, last chunk has keyboard
    assert len(posted_payloads) >= 2
    assert "reply_markup" not in posted_payloads[0]["payload"]
    last_payload = posted_payloads[-1]["payload"]
    assert "reply_markup" in last_payload
    inline_kb = last_payload["reply_markup"]["inline_keyboard"]
    assert len(inline_kb) >= 2  # size row and confirm row

    # answer_callback_query test
    ans = tg.answer_callback_query("cq-999", "Selection received")
    assert ans.get("ok") is True


def test_telegram_plain_start_and_unsupported_update(test_env, monkeypatch):
    """Test /start without SKU and handling of unsupported update objects."""
    client = test_env["client"]
    monkeypatch.setattr("core.channels.TelegramChannel.send_buttons", lambda *args, **kwargs: {"ok": True})

    # Plain /start without deep link SKU
    res_start = client.post(
        "/webhooks/telegram/tenant-alpha",
        headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"},
        json={
            "update_id": 88001,
            "message": {
                "message_id": 20,
                "chat": {"id": 112233, "type": "private"},
                "text": "/start",
            },
        },
    )
    assert res_start.status_code == 200
    assert res_start.json().get("started") is True

    # Unsupported update type (no message or callback_query)
    res_unsupported = client.post(
        "/webhooks/telegram/tenant-alpha",
        headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"},
        json={
            "update_id": 88002,
            "poll": {"id": "poll-1"},
        },
    )
    assert res_unsupported.status_code == 200
    assert res_unsupported.json().get("ignored") == "unsupported_event"


def test_telegram_start_clears_an_unfinished_checkout(test_env, monkeypatch):
    """/start abandons a half-collected order instead of resuming its prompts.

    A live thread sat at the PIN-code step: /start sent the welcome text but left the
    checkout fields in conversation state, so the next message was answered with the
    PIN prompt again, and the customer had no way back to browsing.
    """
    client = test_env["client"]
    db = test_env["db"]
    monkeypatch.setattr("core.channels.TelegramChannel.send_buttons", lambda *args, **kwargs: {"ok": True})

    chat_id = "556677"
    token = current_tenant_id.set("tenant-alpha")
    try:
        conv = ConversationORM(
            tenant_id="tenant-alpha",
            customer_id=chat_id,
            channel="telegram",
            state={
                "active_product_id": "prod-ring-1",
                "checkout_step": "need_pin",
                "pending_question": "checkout_pin",
                "checkout_name": "Priya Sharma",
                "checkout_phone": "9876543210",
                "checkout_address": "203, Chintamani Nagar, Pune",
            },
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(conv)
        db.commit()

        res = client.post(
            "/webhooks/telegram/tenant-alpha",
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"},
            json={
                "update_id": 88010,
                "message": {
                    "message_id": 40,
                    "chat": {"id": int(chat_id), "type": "private"},
                    "text": "/start",
                },
            },
        )
        assert res.status_code == 200
        assert res.json().get("started") is True

        db.expire_all()
        refreshed = db.query(ConversationORM).filter_by(customer_id_hash=conv.customer_id_hash).first()
        state = refreshed.state or {}
        for field in ("checkout_step", "pending_question", "checkout_name",
                      "checkout_phone", "checkout_address", "checkout_pin"):
            assert not state.get(field), f"{field} survived /start"
    finally:
        current_tenant_id.reset(token)


def _capture_sends(monkeypatch):
    """Record what the bot would send instead of calling Telegram."""
    sent: list[dict] = []
    monkeypatch.setattr(
        "core.channels.TelegramChannel.send_buttons",
        lambda self, chat_id, text, buttons: sent.append(
            {"chat_id": chat_id, "text": text, "buttons": buttons}
        ) or {"ok": True},
    )
    monkeypatch.setattr(
        "core.channels.TelegramChannel.send_text",
        lambda self, chat_id, text: sent.append({"chat_id": chat_id, "text": text, "buttons": []})
        or {"ok": True},
    )
    return sent


def _post_update(client, update_id, body):
    return client.post(
        "/webhooks/telegram/tenant-alpha",
        headers={"X-Telegram-Bot-Api-Secret-Token": "secret_token_alpha_xyz_123"},
        json={"update_id": update_id, **body},
    )


def test_telegram_start_opens_the_tappable_main_menu(test_env, monkeypatch):
    """/start offers the menu so a customer never has to guess what to type."""
    sent = _capture_sends(monkeypatch)

    res = _post_update(test_env["client"], 89001, {
        "message": {"message_id": 101, "chat": {"id": 991001, "type": "private"}, "text": "/start"},
    })
    assert res.status_code == 200

    callbacks = [b["callback_data"] for b in sent[-1]["buttons"]]
    assert callbacks == [
        "menu:catalog", "menu:stock", "menu:orders", "escalate_human", "menu:help",
    ]


def test_telegram_menu_catalog_lists_the_sellers_products(test_env, monkeypatch):
    """The catalog screen is built from the tenant's own active products."""
    sent = _capture_sends(monkeypatch)

    res = _post_update(test_env["client"], 89002, {
        "callback_query": {
            "id": "cq-menu-catalog",
            "from": {"id": 991002},
            "message": {"message_id": 102, "chat": {"id": 991002, "type": "private"}},
            "data": "menu:catalog",
        },
    })
    assert res.status_code == 200

    screen = sent[-1]
    assert "Silver Moon Ring" in [b["text"] for b in screen["buttons"]]
    assert {"text": "⬅️ Back to menu", "callback_data": "menu:main"} in screen["buttons"]
    assert any(b["callback_data"] == "product:prod-ring-1" for b in screen["buttons"])


def test_telegram_stock_screen_answers_availability_without_typing(test_env, monkeypatch):
    """Tapping a piece on the stock screen reports its real inventory level."""
    sent = _capture_sends(monkeypatch)

    res = _post_update(test_env["client"], 89003, {
        "callback_query": {
            "id": "cq-stock-ring",
            "from": {"id": 991003},
            "message": {"message_id": 103, "chat": {"id": 991003, "type": "private"}},
            "data": "stock:prod-ring-1",
        },
    })
    assert res.status_code == 200

    screen = sent[-1]
    assert "Silver Moon Ring" in screen["text"]
    assert "10 in stock" in screen["text"]
    assert "1,200" in screen["text"]
    assert any(b["callback_data"] == "confirm_order" for b in screen["buttons"])


def test_telegram_typed_command_reaches_the_same_screen(test_env, monkeypatch):
    """"/stock" typed by hand serves the menu screen, not a language-model reply."""
    sent = _capture_sends(monkeypatch)

    res = _post_update(test_env["client"], 89004, {
        "message": {"message_id": 104, "chat": {"id": 991004, "type": "private"}, "text": "/stock"},
    })
    assert res.status_code == 200
    assert res.json().get("menu_screen") == "menu:stock"
    assert any(b["callback_data"] == "stock:prod-ring-1" for b in sent[-1]["buttons"])


def test_telegram_order_screen_without_an_order_points_somewhere_useful(test_env, monkeypatch):
    """Track-my-order with no order explains what to do next instead of dead-ending."""
    sent = _capture_sends(monkeypatch)

    res = _post_update(test_env["client"], 89005, {
        "callback_query": {
            "id": "cq-orders",
            "from": {"id": 991005},
            "message": {"message_id": 105, "chat": {"id": 991005, "type": "private"}},
            "data": "menu:orders",
        },
    })
    assert res.status_code == 200

    screen = sent[-1]
    assert "couldn't find an order" in screen["text"]
    assert any(b["callback_data"] == "menu:catalog" for b in screen["buttons"])


def test_telegram_menu_buttons_are_laid_out_two_per_row():
    """Menu entries pair up; one-off actions keep a row to themselves."""
    tg = TelegramChannel()
    captured: dict = {}
    tg._post = lambda method, payload, retries=3: captured.update(payload) or {"ok": True}

    tg.send_buttons("chat-1", "Pick one", [
        {"text": "Browse", "callback_data": "menu:catalog"},
        {"text": "Stock", "callback_data": "menu:stock"},
        {"text": "Orders", "callback_data": "menu:orders"},
        {"text": "Talk to a person", "callback_data": "escalate_human"},
    ])

    rows = captured["reply_markup"]["inline_keyboard"]
    assert [len(row) for row in rows] == [2, 1, 1]
    assert rows[-1][0]["callback_data"] == "escalate_human"


def test_telegram_set_my_commands_publishes_the_command_menu():
    """The ☰ button lists the bot's commands, and a transport failure is not fatal."""
    from api.telegram_menu import BOT_COMMANDS

    tg = TelegramChannel()
    calls: list[tuple] = []
    tg._post = lambda method, payload, retries=3: calls.append((method, payload)) or {"ok": True}

    result = tg.set_my_commands(BOT_COMMANDS)
    assert result["ok"] is True
    assert [method for method, _ in calls] == ["setMyCommands", "setChatMenuButton"]
    assert {"command": "stock", "description": "Check what is in stock"} in calls[0][1]["commands"]

    def boom(method, payload, retries=3):
        raise TelegramProviderError("telegram unreachable")

    tg._post = boom
    assert tg.set_my_commands(BOT_COMMANDS)["ok"] is False


def test_telegram_menu_help_and_unknown_screens_return_to_the_menu(test_env, monkeypatch):
    """Help explains the options; an unrecognised screen falls back to the main menu."""
    sent = _capture_sends(monkeypatch)

    _post_update(test_env["client"], 89006, {
        "callback_query": {
            "id": "cq-help", "from": {"id": 991006},
            "message": {"message_id": 106, "chat": {"id": 991006, "type": "private"}},
            "data": "menu:help",
        },
    })
    help_screen = sent[-1]
    assert "Browse products" in help_screen["text"]
    assert help_screen["buttons"] == [{"text": "⬅️ Back to menu", "callback_data": "menu:main"}]

    _post_update(test_env["client"], 89007, {
        "callback_query": {
            "id": "cq-unknown", "from": {"id": 991006},
            "message": {"message_id": 107, "chat": {"id": 991006, "type": "private"}},
            "data": "menu:does-not-exist",
        },
    })
    assert [b["callback_data"] for b in sent[-1]["buttons"]][0] == "menu:catalog"


def test_telegram_product_screen_handles_sold_out_and_removed_pieces(test_env, monkeypatch):
    """A sold-out piece offers restock contact; a removed one re-lists what is left."""
    sent = _capture_sends(monkeypatch)
    db = test_env["db"]

    token = current_tenant_id.set("tenant-alpha")
    try:
        item = db.query(InventoryItemORM).filter_by(product_id="prod-ring-1").one()
        item.quantity = 0
        db.commit()

        _post_update(test_env["client"], 89008, {
            "callback_query": {
                "id": "cq-soldout", "from": {"id": 991008},
                "message": {"message_id": 108, "chat": {"id": 991008, "type": "private"}},
                "data": "product:prod-ring-1",
            },
        })
        screen = sent[-1]
        assert "sold out right now" in screen["text"]
        assert any(b["callback_data"] == "escalate_human" for b in screen["buttons"])
        assert not any(b["callback_data"] == "confirm_order" for b in screen["buttons"])

        _post_update(test_env["client"], 89009, {
            "callback_query": {
                "id": "cq-missing", "from": {"id": 991008},
                "message": {"message_id": 109, "chat": {"id": 991008, "type": "private"}},
                "data": "product:prod-does-not-exist",
            },
        })
        assert "isn't in the collection any more" in sent[-1]["text"]

        item.quantity = 10
        db.commit()
    finally:
        current_tenant_id.reset(token)


def test_telegram_order_screen_shows_the_latest_order(test_env, monkeypatch):
    """Track-my-order reports the customer's most recent order and its status."""
    from db.conversation_models import OrderORM
    from db.pii import customer_lookup_hash as _hash

    sent = _capture_sends(monkeypatch)
    db = test_env["db"]
    chat_id = "991010"

    token = current_tenant_id.set("tenant-alpha")
    try:
        db.add(OrderORM(
            tenant_id="tenant-alpha",
            order_id="SP-MENU-1",
            customer_id=chat_id,
            customer_id_hash=_hash(chat_id, "tenant-alpha"),
            product_id="prod-ring-1",
            product_name="Silver Moon Ring",
            quantity=1,
            unit_price=1200.0,
            status="awaiting_payment",
            created_at=utcnow(),
        ))
        db.commit()

        _post_update(test_env["client"], 89010, {
            "callback_query": {
                "id": "cq-order-1", "from": {"id": int(chat_id)},
                "message": {"message_id": 110, "chat": {"id": int(chat_id), "type": "private"}},
                "data": "menu:orders",
            },
        })

        screen = sent[-1]
        assert "SP-MENU-1" in screen["text"]
        assert "awaiting payment" in screen["text"]
    finally:
        current_tenant_id.reset(token)


def test_telegram_menu_words_and_commands_resolve_to_screens():
    """Typed words map to the same screens as the buttons; other text does not."""
    from api.telegram_menu import resolve_command

    assert resolve_command("/catalog") == "menu:catalog"
    assert resolve_command("/support") == "escalate_human"
    assert resolve_command("  MENU  ") == "menu:main"
    assert resolve_command("/stock@AlphaStoreBot") == "menu:stock"
    assert resolve_command("do you have the moonstone ring") is None


def test_telegram_polling_worker_publishes_the_command_menu(test_env, monkeypatch):
    """A bot configured by token alone still gets its command menu registered."""
    from api import telegram_worker

    published: list[list[dict]] = []
    monkeypatch.setattr(
        "core.channels.TelegramChannel.set_my_commands",
        lambda self, commands: published.append(commands) or {"ok": True},
    )

    telegram_worker._register_command_menu("tenant-alpha")
    assert published and {"command": "catalog", "description": "Browse products"} in published[0]

    # A failure here must not stop the worker from starting.
    monkeypatch.setattr(
        "core.channels.TelegramChannel.set_my_commands",
        lambda self, commands: (_ for _ in ()).throw(RuntimeError("telegram down")),
    )
    telegram_worker._register_command_menu("tenant-alpha")


def test_a_failed_turn_tells_the_customer_instead_of_going_silent(test_env, monkeypatch):
    """A locked database once swallowed a checkout reply, stranding the customer.

    The reservation UPDATE raised "database is locked" at the final step of a live
    order, the turn rolled back, and nothing was sent - so the next thing the customer
    typed was answered with the previous prompt, as if the bot had ignored them.
    """
    client = test_env["client"]
    sent = _capture_sends(monkeypatch)

    def _explode(*args, **kwargs):
        raise OperationalError("UPDATE inventory_items", {}, Exception("database is locked"))

    monkeypatch.setattr("api.routes_telegram.process_incoming_message", _explode)

    response = _post_update(client, 94321, {
        "message": {
            "message_id": 7001,
            "chat": {"id": 5148563212},
            "from": {"id": 5148563212, "first_name": "Lalit"},
            "text": "411046",
        }
    })

    assert response.status_code == 200
    assert response.json()["status"] == "processing_failed"
    assert sent, "the customer must hear something when the turn fails"
    notice = sent[-1]["text"].lower()
    assert "something went wrong" in notice
    assert "once more" in notice


def test_typing_indicator_runs_for_the_length_of_a_slow_turn(monkeypatch):
    """A slow turn shows "typing..." instead of silence, and refreshes it.

    Telegram clears the indicator after about five seconds, so one call at the start
    is not enough: a 35-second model call looked exactly like a bot that had stopped.
    """
    import api.routes_telegram as routes_telegram

    monkeypatch.setattr("api.routes_telegram.settings.TELEGRAM_TYPING_INDICATOR", True, raising=False)
    monkeypatch.setattr("api.routes_telegram.TYPING_REFRESH_SECONDS", 0.01)

    pings: list[str] = []
    channel = SimpleNamespace(send_typing=lambda chat_id: pings.append(chat_id))

    with routes_telegram._typing_while_working(channel, "555"):
        time.sleep(0.08)

    assert len(pings) >= 2, "the indicator must be refreshed, not sent once"
    assert set(pings) == {"555"}

    settled = len(pings)
    time.sleep(0.05)
    assert len(pings) == settled, "the refresh must stop once the reply is ready"


def test_typing_indicator_can_be_switched_off(monkeypatch):
    """Tests run with it off, so no suite makes an outbound Telegram call."""
    import api.routes_telegram as routes_telegram

    monkeypatch.setattr("api.routes_telegram.settings.TELEGRAM_TYPING_INDICATOR", False, raising=False)
    pings: list[str] = []
    channel = SimpleNamespace(send_typing=lambda chat_id: pings.append(chat_id))

    with routes_telegram._typing_while_working(channel, "555"):
        pass

    assert pings == []


def test_a_failed_typing_ping_never_costs_the_customer_a_reply(monkeypatch):
    """The indicator is cosmetic; a Telegram outage on it must not break the turn."""
    import api.routes_telegram as routes_telegram

    monkeypatch.setattr("api.routes_telegram.settings.TELEGRAM_TYPING_INDICATOR", True, raising=False)
    monkeypatch.setattr("api.routes_telegram.TYPING_REFRESH_SECONDS", 0.01)

    def _explode(chat_id):
        raise TelegramProviderError("sendChatAction failed")

    channel = SimpleNamespace(send_typing=_explode)
    with routes_telegram._typing_while_working(channel, "555"):
        time.sleep(0.03)
