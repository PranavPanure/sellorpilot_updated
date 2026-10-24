"""Regression checks for public endpoint security and unpaid-order expiry."""
from datetime import timedelta
import asyncio
import json

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from agents.inventory.service import SQLiteInventoryService
from api.main import app
from api.routes_orders import expire_unpaid_orders, place_order_record, razorpay_webhook
from core.config import settings
from core.llm_budget import consume_llm_budget
from core.rate_limit import limiter
from core.time import utcnow
from db.base import Base
from db.conversation_models import OrderORM
from db.inventory_models import InventoryItemORM, ProductORM
from db.security_models import LLMDailyUsageORM
import db.conversation_models  # noqa: F401
import db.inventory_models  # noqa: F401
import db.security_models  # noqa: F401


def test_seller_browser_session_uses_http_only_cookie_and_no_storage_token():
    previous_token = settings.SELLER_API_TOKEN
    previous_env = settings.APP_ENV
    settings.SELLER_API_TOKEN = "phase2-test-token"
    settings.APP_ENV = "development"
    try:
        with TestClient(app) as client:
            client.headers.pop("Authorization", None)
            login = client.post("/auth/session", json={"token": "phase2-test-token"})
            assert login.status_code == 200
            cookie = login.headers["set-cookie"].lower()
            assert "httponly" in cookie and "samesite=strict" in cookie
            assert "phase2-test-token" not in login.text
            assert client.get("/auth/session").json() == {"authenticated": True}
            client.delete("/auth/session")
            assert client.get("/auth/session").status_code == 401
    finally:
        settings.SELLER_API_TOKEN = previous_token
        settings.APP_ENV = previous_env


def test_security_headers_and_request_size_limit():
    with TestClient(app) as client:
        response = client.get("/health")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"]
        assert "default-src 'self'" in response.headers["content-security-policy"]
        preflight = client.options("/auth/session", headers={
            "Origin": "http://localhost:8000", "Access-Control-Request-Method": "POST",
        })
        assert preflight.status_code == 200
        assert preflight.headers.get("content-security-policy")
        oversized = client.post("/chat/message", content=b"{}", headers={
            "Content-Type": "application/json", "Content-Length": str(settings.MAX_REQUEST_BODY_BYTES + 1),
        })
        assert oversized.status_code == 413
        assert oversized.json()["error"]["code"] == "request_too_large"


def test_budget_is_daily_and_scoped_to_tenant(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'budget.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "LLM_DAILY_CALL_LIMIT", 2)
    with sessions() as db:
        assert consume_llm_budget(db, "tenant-a")
        assert consume_llm_budget(db, "tenant-a")
        assert not consume_llm_budget(db, "tenant-a")
        assert consume_llm_budget(db, "tenant-b")
        db.commit()
        assert db.query(LLMDailyUsageORM).filter_by(tenant_id="tenant-a").one().call_count == 2
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_order_expiry_restores_stock_exactly_once_and_never_restores_paid(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'expiry.sqlite'}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "ORDER_EXPIRY_MINUTES", 30)
    with sessions() as db:
        db.add(ProductORM(id="expire-item", name="Expiry item", price=10, category="Test", material="Steel", description="Test"))
        db.add(InventoryItemORM(product_id="expire-item", quantity=5, low_stock_threshold=2))
        db.commit()
        inventory = SQLiteInventoryService(sessions)
        created = place_order_record(db, inventory, customer_id="web-" + "a" * 32, product_id="expire-item", quantity=2,
            customer_name="Test Buyer", customer_phone="9876543210", shipping_address="1 Example Road", postal_code="302001")
        order = db.query(OrderORM).filter_by(order_id=created["order_id"]).one()
        order.created_at = utcnow() - timedelta(minutes=31)
        db.commit()
        assert inventory.get_stock("expire-item").quantity == 3
        assert expire_unpaid_orders(db) == 1
        assert expire_unpaid_orders(db) == 0
        assert inventory.get_stock("expire-item").quantity == 5
        assert order.status == "cancelled" and order.stock_restored

        paid = OrderORM(order_id="SP-PAID-001", customer_id="web-" + "b" * 32, product_id="expire-item",
            product_name="Expiry item", quantity=1, unit_price=10, status="paid",
            created_at=utcnow() - timedelta(hours=1), stock_restored=False)
        db.add(paid)
        db.commit()
        assert expire_unpaid_orders(db) == 0
        assert inventory.get_stock("expire-item").quantity == 5
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_frontend_does_not_persist_seller_token():
    from pathlib import Path
    source = (Path(__file__).parents[1] / "web" / "app.js").read_text(encoding="utf-8")
    assert "sessionStorage" not in source
    assert "seller-token" not in source or "#seller-token" in source


def test_llm_budget_exhaustion_returns_human_followup_message(monkeypatch):
    monkeypatch.setattr(settings, "LLM_DAILY_CALL_LIMIT", 0)
    with TestClient(app) as client:
        response = client.post("/chat/message", json={
            "message_id": "budget-test", "customer_id": "web-" + "c" * 32,
            "channel": "website", "text": "Can you help me?",
        })
    assert response.status_code == 200
    action = response.json()["action"]
    assert action["escalate"] is True
    assert "person will reply" in action["response_text"]


def test_chat_enforces_per_session_rate_limit():
    limiter.reset()
    customer_id = "web-" + "e" * 32
    with TestClient(app) as client:
        responses = [client.post("/chat/message", json={
            "message_id": f"limited-{index}", "customer_id": customer_id,
            "channel": "website", "text": "Hello",
        }) for index in range(31)]
    limiter.reset()
    assert all(response.status_code == 200 for response in responses[:30])
    assert responses[-1].status_code == 429
    assert responses[-1].json()["error"]["code"] == "rate_limited"


def test_payment_failed_webhook_is_idempotent_and_restores_stock_once(tmp_path, monkeypatch):
    from starlette.requests import Request
    from core.payments import razorpay_gateway

    engine = create_engine(f"sqlite:///{tmp_path / 'failed-payment.sqlite'}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    with sessions() as db:
        db.add(ProductORM(id="payment-item", name="Payment item", price=10, category="Test", material="Steel", description="Test"))
        db.add(InventoryItemORM(product_id="payment-item", quantity=3, low_stock_threshold=1))
        db.add(OrderORM(order_id="SP-PAY-001", customer_id="web-" + "d" * 32,
            product_id="payment-item", product_name="Payment item", quantity=2, unit_price=10,
            status="pending_payment", razorpay_order_id="rzp-order-1", created_at=utcnow()))
        db.commit()

    raw = json.dumps({"event": "payment.failed", "payload": {"payment": {"entity": {
        "order_id": "rzp-order-1", "id": "rzp-payment-1", "amount": 2000, "currency": "INR",
    }}}}).encode()
    monkeypatch.setattr(razorpay_gateway, "verify_webhook_signature", lambda body, signature: True)

    def call(event_key):
        consumed = False
        async def receive():
            nonlocal consumed
            if consumed:
                return {"type": "http.disconnect"}
            consumed = True
            return {"type": "http.request", "body": raw, "more_body": False}
        request = Request({"type": "http", "method": "POST", "path": "/webhooks/razorpay", "headers": [], "query_string": b"", "server": ("test", 443), "client": ("test", 1), "scheme": "https", "http_version": "1.1"}, receive)
        with sessions() as db:
            return asyncio.run(razorpay_webhook(request, "valid", event_key, db))

    assert call("evt-payment-failed-1")["status"] == "processed"
    assert call("evt-payment-failed-1")["status"] == "already_processed"
    with sessions() as db:
        order = db.query(OrderORM).filter_by(order_id="SP-PAY-001").one()
        stock = db.query(InventoryItemORM).filter_by(product_id="payment-item").one()
        assert order.status == "payment_failed" and order.stock_restored
        assert stock.quantity == 5
    Base.metadata.drop_all(engine)
    engine.dispose()
