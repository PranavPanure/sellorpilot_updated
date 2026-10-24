"""Integration tests for FastAPI chat webhook and conversation endpoints."""

from datetime import datetime
from core.time import utcnow
import pytest
from fastapi.testclient import TestClient
from api.main import app
from db.base import Base, engine
from core.config import settings


@pytest.fixture(scope="module")
def client():
    previous_token = settings.SELLER_API_TOKEN
    settings.SELLER_API_TOKEN = "test-seller-token"
    # Ensure fresh DB tables for tests
    Base.metadata.create_all(bind=engine)
    with TestClient(app) as test_client:
        test_client.headers.update({"Authorization": "Bearer test-seller-token"})
        yield test_client
    # Clean up test conversation rows while preserving table schema
    from db.conversation_models import ConversationORM, MessageORM, OrderORM
    from db.base import SessionLocal
    with SessionLocal() as db:
        db.query(MessageORM).delete()
        db.query(ConversationORM).delete()
        db.query(OrderORM).delete()
        db.commit()
    settings.SELLER_API_TOKEN = previous_token


def test_health_check_endpoint(client):
    """Verify liveness and that live inventory mode is reported accurately."""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["mocks_enabled"] is settings.USE_MOCKS


@pytest.mark.parametrize("channel", ["whatsapp", "instagram"])
def test_public_chat_rejects_meta_channel_spoofing(client, channel):
    response = client.post("/chat/message", json={
        "message_id": f"spoof-{channel}", "customer_id": "919876543210",
        "channel": channel, "text": "Please send me an order update.",
    })
    assert response.status_code == 403


def test_legacy_unverified_webhook_route_is_not_available(client):
    response = client.post("/webhook/message", json={
        "message_id": "unverified", "customer_id": "919876543210",
        "channel": "whatsapp", "text": "Hello",
    })
    assert response.status_code in (404, 405)


def test_public_website_message_in_stock(client):
    """Verify public website chat handles an in-stock inquiry."""
    payload = {
        "message_id": "test-msg-101",
        "customer_id": "web-test-customer-1-0123456789abcdef0123456789abcdef",
        "channel": "website",
        "text": "Do you have the Moonstone Wire-Wrapped Ring in size 7?",
        "timestamp": utcnow().isoformat(),
    }
    response = client.post("/chat/message", json=payload)
    assert response.status_code == 200
    data = response.json()

    assert data["status"] == "success"
    assert "conversation_id" in data
    action = data["action"]
    assert action["agent"] == "commerce"
    assert action["intent"] == "stock_query"
    assert action["product_id"] == "prod-101"
    assert action["escalate"] is False
    assert "1,450" in action["response_text"]


def test_webhook_message_idempotency(client):
    """Verify duplicate message_id is ignored and marked already_processed."""
    payload = {
        "message_id": "test-msg-idempotent-99",
        "customer_id": "web-test-customer-2-0123456789abcdef0123456789abcdef",
        "channel": "website",
        "text": "How much is the Raw Emerald Pendant?",
        "timestamp": utcnow().isoformat(),
    }
    # First attempt: processed
    res1 = client.post("/chat/message", json=payload)
    assert res1.status_code == 200
    assert res1.json()["status"] == "success"

    # Second attempt: detected as duplicate
    res2 = client.post("/chat/message", json=payload)
    assert res2.status_code == 200
    assert res2.json()["status"] == "already_processed"
    assert "Duplicate message ignored" in res2.json()["notice"]


def test_website_chat_and_seller_reply_are_persisted(client):
    customer_id = "web-test-session-8a44-0123456789abcdef0123456789abcdef"
    message = {
        "message_id": "same-client-id",
        "customer_id": customer_id,
        "channel": "website",
        "text": "Hello",
    }
    response = client.post("/chat/message", json=message)
    assert response.status_code == 200
    transcript = client.get(f"/chat/session/{customer_id}")
    assert [m["sender"] for m in transcript.json()["messages"]] == ["customer", "agent"]

    conversation_id = response.json()["conversation_id"]
    reply = client.post(f"/conversations/{conversation_id}/reply", json={"text": "The studio can help."})
    assert reply.status_code == 200
    transcript = client.get(f"/chat/session/{customer_id}")
    assert transcript.json()["messages"][-1]["sender"] == "seller"
    assert transcript.json()["messages"][-1]["text"] == "The studio can help."


def test_website_message_ids_are_scoped_to_customer(client):
    body = {"message_id": "reused-id", "channel": "website", "text": "Hello"}
    first = client.post("/chat/message", json={**body, "customer_id": "web-session-one-0123456789abcdef0123456789abcdef"})
    second = client.post("/chat/message", json={**body, "customer_id": "web-session-two-0123456789abcdef0123456789abcdef"})
    assert first.status_code == second.status_code == 200
    assert first.json()["conversation_id"] != second.json()["conversation_id"]


def test_webhook_message_escalation_flow(client):
    """Verify customer complaint triggers escalation flag and reasons."""
    payload = {
        "message_id": "test-msg-complaint-500",
        "customer_id": "web-test-customer-3-0123456789abcdef0123456789abcdef",
        "channel": "website",
        "text": "The ring broke after one day! I am furious and want a refund immediately!",
        "timestamp": utcnow().isoformat(),
    }
    response = client.post("/chat/message", json=payload)
    assert response.status_code == 200
    data = response.json()

    assert data["status"] == "success"
    action = data["action"]
    assert action["escalate"] is True
    assert action["escalation_reason"] is not None


def test_chat_order_request_routes_to_checkout_for_delivery_details(client):
    payload = {
        "message_id": "test-msg-order-request",
        "customer_id": "web-test-order-0123456789abcdef0123456789abcdef",
        "channel": "website",
        "text": "Please place the order for Moonstone Wire-Wrapped Ring",
        "timestamp": utcnow().isoformat(),
    }
    response = client.post("/chat/message", json=payload)
    assert response.status_code == 200
    action = response.json()["action"]
    assert action["intent"] == "order_request"
    assert action["product_id"] == "prod-101"
    assert "delivery address" in action["response_text"].lower()


def test_storefront_checkout_persists_order_and_reserves_stock(client):
    response = client.post("/orders", json={
        "product_id": "prod-101", "quantity": 1, "customer_id": "web-order-customer-0123456789abcdef0123456789abcdef",
        "customer_name": "Asha Rao", "customer_phone": "9876543210",
        "shipping_address": "10 Garden Lane, Jaipur", "postal_code": "302001",
    })
    assert response.status_code == 201
    assert response.json()["status"] == "awaiting_payment"
    assert response.json()["postal_code"] == "302001"
    assert response.json()["order_id"].startswith("SP-")


def test_get_conversations_list(client):
    """Verify GET /conversations lists conversation threads with message counts."""
    response = client.get("/conversations")
    assert response.status_code == 200
    conversations = response.json()
    assert isinstance(conversations, list)
    assert len(conversations) >= 2

    # Check conversation fields
    conv = conversations[0]
    assert "id" in conv
    assert "customer_id" in conv
    assert "channel" in conv
    assert "message_count" in conv
    assert conv["message_count"] >= 2  # Customer message + Agent response


def test_get_conversation_by_id(client):
    """Verify GET /conversations/{id} returns message thread history."""
    # First get list to find an existing ID
    list_res = client.get("/conversations")
    conv_id = list_res.json()[0]["id"]

    # Get specific history
    response = client.get(f"/conversations/{conv_id}")
    assert response.status_code == 200
    data = response.json()

    assert data["id"] == conv_id
    assert "messages" in data
    assert len(data["messages"]) >= 2
    assert data["messages"][0]["sender"] == "customer"
    assert data["messages"][1]["sender"] == "agent"


def test_get_nonexistent_conversation_404(client):
    """Verify 404 is returned for invalid conversation IDs."""
    response = client.get("/conversations/999999")
    assert response.status_code == 404
