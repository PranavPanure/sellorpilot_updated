"""Regression coverage for Phase 1 inventory, webhook, and fulfillment defects."""
from concurrent.futures import ThreadPoolExecutor
import os
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from agents.inventory.service import SQLiteInventoryService
from api.routes_chat import get_website_chat_session
from api.routes_inventory import InventoryItemResponse
from db.base import Base
from db.inventory_models import InventoryAlertORM, InventoryAuditORM, InventoryItemORM, ProductORM
from db.conversation_models import OrderORM
import db.conversation_models  # noqa: F401
import db.inventory_models  # noqa: F401


@pytest.fixture
def db_context(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase1.sqlite'}", connect_args={"check_same_thread": False, "timeout": 30}, poolclass=NullPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    with sessions() as db:
        db.add(ProductORM(id="phase1-item", name="Phase One", price=20, category="Test", material="Steel", description="Test product"))
        db.add(InventoryItemORM(product_id="phase1-item", quantity=10, low_stock_threshold=7))
        db.commit()
    yield engine, sessions, SQLiteInventoryService(sessions)
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_resolved_alerts_are_hidden_and_timestamped(db_context):
    _, sessions, service = db_context
    with sessions() as db:
        alert = InventoryAlertORM(product_id="phase1-item", type="low_stock", message="low", resolved=False)
        db.add(alert)
        db.commit()
    service.adjust_stock("phase1-item", 10)
    with sessions() as db:
        alert = db.query(InventoryAlertORM).one()
        assert alert.resolved and alert.resolved_at is not None
    assert service.get_alerts() == []


def test_reserve_is_atomic_and_deduplicates_low_stock_alerts(db_context):
    _, sessions, service = db_context
    with sessions() as db:
        db.query(InventoryItemORM).filter_by(product_id="phase1-item").update({"quantity": 10})
        db.commit()
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda _: service.reserve("phase1-item", 1), range(12)))
    assert sum(results) == 10
    with sessions() as db:
        assert db.query(InventoryItemORM).filter_by(product_id="phase1-item").one().quantity == 0
        assert db.query(InventoryAlertORM).filter_by(product_id="phase1-item", type="low_stock", resolved=False).count() <= 1
        assert db.query(InventoryAuditORM).filter_by(product_id="phase1-item", field="stock").count() == 10


def test_adjust_stock_is_atomic_for_concurrent_decrements(db_context):
    _, sessions, service = db_context
    with sessions() as db:
        db.query(InventoryItemORM).filter_by(product_id="phase1-item").update({"quantity": 10})
        db.commit()
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda _: service.adjust_stock("phase1-item", -2)[0], range(10)))
    assert sum(results) == 5
    with sessions() as db:
        assert db.query(InventoryItemORM).filter_by(product_id="phase1-item").one().quantity == 0
        assert db.query(InventoryAuditORM).filter_by(product_id="phase1-item", field="stock").count() == 5


def test_inventory_response_exposes_threshold(db_context):
    _, _, service = db_context
    row = service.get_all_products_with_stock()[0]
    response = InventoryItemResponse.model_validate(row)
    assert response.low_stock_threshold == 7


@pytest.mark.postgres
def test_postgres_atomic_reservation_when_configured():
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL is not configured")
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    product_id = f"phase1-{uuid.uuid4().hex}"
    try:
        with sessions() as db:
            db.add(ProductORM(id=product_id, name="Concurrent", price=1, category="Test", material="Steel", description="Test"))
            db.add(InventoryItemORM(product_id=product_id, quantity=10, low_stock_threshold=2))
            db.commit()
        service = SQLiteInventoryService(sessions)
        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(lambda _: service.reserve(product_id, 1), range(20)))
        assert sum(results) == 10
        with sessions() as db:
            assert db.query(InventoryItemORM).filter_by(product_id=product_id).one().quantity == 0
    finally:
        with sessions() as db:
            db.query(InventoryAlertORM).filter_by(product_id=product_id).delete()
            db.query(InventoryAuditORM).filter_by(product_id=product_id).delete()
            db.query(InventoryItemORM).filter_by(product_id=product_id).delete()
            db.query(ProductORM).filter_by(id=product_id).delete()
            db.commit()
        engine.dispose()


def test_concurrent_webhook_duplicate_returns_cached_result(tmp_path, monkeypatch):
    from api.main import app
    from api.routes_inventory import get_inventory_service
    from db.base import get_db
    from core.time import utcnow

    engine = create_engine(f"sqlite:///{tmp_path / 'webhook.sqlite'}", connect_args={"check_same_thread": False, "timeout": 30}, poolclass=NullPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)

    def override_db():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_inventory_service] = lambda: SQLiteInventoryService(sessions)
    try:
        with TestClient(app) as client:
            original = app.state.orchestrator.process_event
            def delayed(event):
                import time
                time.sleep(0.15)
                return original(event)
            monkeypatch.setattr(app.state.orchestrator, "process_event", delayed)
            payload = {"message_id": "concurrent-id-1", "customer_id": "web-" + "a" * 32,
                       "channel": "website", "text": "Hello", "timestamp": utcnow().isoformat()}
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(lambda _: client.post("/chat/message", json=payload), range(2)))
            assert [response.status_code for response in responses] == [200, 200]
            assert sorted(response.json()["status"] for response in responses) == ["already_processed", "success"]
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_inventory_service, None)
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_create_and_update_product_support_instagram_and_price_audit(tmp_path):
    from api.main import app
    from api.routes_inventory import get_inventory_service
    from core.config import settings
    from db.base import get_db

    engine = create_engine(f"sqlite:///{tmp_path / 'products.sqlite'}", connect_args={"check_same_thread": False}, poolclass=NullPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    def override_db():
        with sessions() as db:
            yield db
    previous_token = settings.SELLER_API_TOKEN
    settings.SELLER_API_TOKEN = "phase1-test-token"
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_inventory_service] = lambda: SQLiteInventoryService(sessions)
    try:
        with TestClient(app) as client:
            client.headers["Authorization"] = "Bearer phase1-test-token"
            created = client.post("/inventory/products", json={"name": "Test Ring", "price": 20,
                "category": "Rings", "material": "Steel", "description": "A test ring", "quantity": 0,
                "low_stock_threshold": 6, "posted_on_instagram": True})
            assert created.status_code == 201
            product_id = created.json()["product_id"]
            assert created.json()["posted_on_instagram"] is True
            assert created.json()["low_stock_threshold"] == 6
            updated = client.patch(f"/inventory/products/{product_id}", json={"price": 22, "description": "Updated test ring"})
            assert updated.status_code == 200 and updated.json()["price"] == 22
            toggled = client.patch(f"/inventory/products/{product_id}/posted-on-instagram", json={"posted_on_instagram": False})
            assert toggled.status_code == 200 and toggled.json()["posted_on_instagram"] is False
            with sessions() as db:
                assert db.query(InventoryAuditORM).filter_by(product_id=product_id, field="price").count() == 1
                alert = db.query(InventoryAlertORM).filter_by(product_id=product_id, type="posted_but_out_of_stock").one()
                assert alert.resolved and alert.resolved_at is not None
            archived = client.delete(f"/inventory/products/{product_id}")
            assert archived.status_code == 204
            assert client.get("/inventory").json() == []
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_inventory_service, None)
        settings.SELLER_API_TOKEN = previous_token
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_fulfillment_persists_tracking_and_label_retry(tmp_path, monkeypatch):
    from api.routes_orders import FulfillmentPayload, create_fulfillment, retry_order_label
    from core.shipping import ShippingProviderError

    engine = create_engine(f"sqlite:///{tmp_path / 'orders.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    with sessions() as db:
        order = OrderORM(order_id="SP-PHASE1", customer_id="c", customer_name="Customer",
            customer_phone="12345678", customer_email="a@example.test", shipping_address="Address here",
            shipping_city="Delhi", shipping_state="Delhi", postal_code="110001", product_id="p",
            product_name="Product", quantity=1, unit_price=10, status="paid")
        db.add(order)
        db.commit()
        monkeypatch.setattr("api.routes_orders.shiprocket.create_order", lambda **kwargs: {"shipment_id": "s-1", "tracking_url": "https://track.example/s-1"})
        monkeypatch.setattr("api.routes_orders.shiprocket.assign_awb", lambda _shipment_id: {"awb_code": "awb-1", "courier_name": "Courier"})
        def fail_label(_shipment_id):
            raise ShippingProviderError("label unavailable")
        monkeypatch.setattr("api.routes_orders.shiprocket.generate_label", fail_label)
        result = create_fulfillment("SP-PHASE1", FulfillmentPayload(package_length_cm=10, package_breadth_cm=10,
            package_height_cm=2, package_weight_kg=.2), None, db)
        assert result["tracking_url"] == "https://track.example/s-1"
        monkeypatch.setattr("api.routes_orders.shiprocket.generate_label", lambda _shipment_id: "https://label.example/s-1")
        retried = retry_order_label("SP-PHASE1", None, db)
        assert retried["label_url"] == "https://label.example/s-1"
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_session_endpoint_rejects_short_guessable_ids(db_context):
    _, sessions, _ = db_context
    with sessions() as db, pytest.raises(HTTPException) as error:
        get_website_chat_session("web-short", db)
    assert error.value.status_code == 404


def test_inventory_alert_timestamp_column_exists(db_context):
    assert hasattr(InventoryAlertORM, "resolved_at")


def test_product_archive_and_audit_models_exist():
    assert hasattr(ProductORM, "is_active")
    assert "inventory_audits" in Base.metadata.tables


def test_product_management_and_instagram_routes_are_registered():
    from api.main import app
    paths = app.openapi()["paths"]
    assert "patch" in paths["/inventory/products/{product_id}"]
    assert "delete" in paths["/inventory/products/{product_id}"]
    assert "patch" in paths["/inventory/products/{product_id}/posted-on-instagram"]


def test_label_retry_route_is_registered():
    from api.main import app
    assert "post" in app.openapi()["paths"]["/orders/{order_id}/label"]


def test_shiprocket_exposes_tracking_url_from_create_response(monkeypatch):
    from core.shipping import ShiprocketClient
    import core.shipping as shipping

    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"shipment_id": 123, "tracking_url": "https://track.example/123"}

    monkeypatch.setattr(shipping.httpx, "post", lambda *args, **kwargs: Response())
    client = ShiprocketClient()
    monkeypatch.setattr(client, "_auth_headers", lambda: {})
    result = client.create_order(order_id="order", customer_name="A B", phone="123", email="a@b.c",
        address="address", city="city", state="state", postal_code="123456", product_name="p",
        quantity=1, unit_price=1, length_cm=1, breadth_cm=1, height_cm=1, weight_kg=1)
    assert result["tracking_url"] == "https://track.example/123"

