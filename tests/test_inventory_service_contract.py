"""Contract Tests for InventoryService Providers (Local, Shopify, WooCommerce).

Ensures all providers satisfy the exact same behavioral contract:
1. Product loading & deterministic search
2. Variant discovery and per-variant stock tracking (sizes/colors)
3. Product-level and variant-level stock retrieval
4. Atomic stock reservation (positive, zero-negative, oversell protection)
5. Stock adjustments with delta bounds
6. Order creation back into the store
7. Catalog reconciliation using recorded fixtures
8. Strict InventoryService typing.Protocol conformance
9. ConversationalCommerceAgent integration reading prices and stock ONLY via the service
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from agents.commerce.agent import ConversationalCommerceAgent
from agents.inventory.service import SQLiteInventoryService
from agents.inventory.shopify_provider import ShopifyClient, ShopifyInventoryService
from agents.inventory.woocommerce_provider import WooCommerceClient, WooCommerceInventoryService
from core.interfaces import InventoryService
from core.schemas import IncomingMessage, Intent, InventoryAlert, Product, ProductVariant, StockStatus
from db.base import Base
import db.conversation_models  # noqa: F401
import db.inventory_models  # noqa: F401
from scripts.seed_db import seed_database

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture
def test_db_factory():
    """Create a clean isolated SQLite database session factory for each test run."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    seed_database(db_session=session_factory())
    yield session_factory
    Base.metadata.drop_all(bind=engine)


@pytest.fixture(params=["sqlite", "shopify", "woocommerce"])
def inventory_provider(request, test_db_factory) -> tuple[str, InventoryService, str]:
    """Parametrized fixture providing each InventoryService implementation."""
    provider_name = request.param

    if provider_name == "sqlite":
        service = SQLiteInventoryService(session_factory=test_db_factory)
        test_product_id = "prod-101"
        return provider_name, service, test_product_id

    elif provider_name == "shopify":
        client = ShopifyClient(
            shop_domain="test-store.myshopify.com",
            access_token="shpat_test123",
            fixtures_dir=FIXTURES_DIR / "shopify",
        )
        service = ShopifyInventoryService(
            tenant_id="default",
            session_factory=test_db_factory,
            client=client,
        )
        service.reconcile_catalog()
        test_product_id = "shopify-8101234567"
        return provider_name, service, test_product_id

    elif provider_name == "woocommerce":
        client = WooCommerceClient(
            store_url="https://test-woo.example.com",
            consumer_key="ck_test123",
            consumer_secret="cs_test123",
            fixtures_dir=FIXTURES_DIR / "woocommerce",
        )
        service = WooCommerceInventoryService(
            tenant_id="default",
            session_factory=test_db_factory,
            client=client,
        )
        service.reconcile_catalog()
        test_product_id = "wc-401"
        return provider_name, service, test_product_id


# ---------------------------------------------------------------------------
# Contract Suite: Executed identically against all three providers
# ---------------------------------------------------------------------------

def test_contract_protocol_conformance(inventory_provider):
    """Every provider must conform to typing.Protocol runtime check."""
    _, service, _ = inventory_provider
    assert isinstance(service, InventoryService)


def test_contract_find_products_and_search(inventory_provider):
    """All providers must load catalog and support deterministic keyword search."""
    _, service, test_product_id = inventory_provider
    all_products = service.find_products("")
    assert len(all_products) >= 2
    assert all(isinstance(p, Product) for p in all_products)
    assert any(p.id == test_product_id for p in all_products)

    # Search by keyword
    search_results = service.find_products("Emerald")
    assert len(search_results) >= 1
    assert any("emerald" in p.name.lower() or "emerald" in p.description.lower() for p in search_results)


def test_contract_find_variants(inventory_provider):
    """All providers must return variants with size, color, SKU, and price."""
    _, service, test_product_id = inventory_provider
    variants = service.find_variants(test_product_id)
    assert len(variants) >= 2
    assert all(isinstance(v, ProductVariant) for v in variants)
    for v in variants:
        assert v.product_id == test_product_id
        assert v.price > 0
        assert v.id is not None


def test_contract_get_stock_product_level(inventory_provider):
    """StockStatus for valid product must return non-negative quantity."""
    _, service, test_product_id = inventory_provider
    stock = service.get_stock(test_product_id)
    assert stock is not None
    assert isinstance(stock, StockStatus)
    assert stock.product_id == test_product_id
    assert stock.quantity >= 0

    # Non-existent product returns None
    assert service.get_stock("non-existent-product-id-999") is None


def test_contract_get_stock_variant_level(inventory_provider):
    """StockStatus for specific variant ID or size/color returns variant-level stock."""
    _, service, test_product_id = inventory_provider
    variants = service.find_variants(test_product_id)
    assert len(variants) > 0

    target_variant = variants[0]
    stock_by_id = service.get_stock(test_product_id, variant_id=target_variant.id)
    assert stock_by_id is not None
    assert stock_by_id.variant_id == target_variant.id
    assert stock_by_id.quantity == target_variant.quantity

    if target_variant.size:
        stock_by_size = service.get_stock(test_product_id, size=target_variant.size)
        assert stock_by_size is not None
        assert stock_by_size.size == target_variant.size


def test_contract_reserve_atomic_and_oversell_protection(inventory_provider):
    """Reservation must atomically decrement stock and prevent overselling."""
    _, service, test_product_id = inventory_provider
    initial_stock = service.get_stock(test_product_id)
    assert initial_stock is not None

    if initial_stock.quantity < 1:
        service.adjust_stock(test_product_id, 5, "Setup for reservation test")
        initial_stock = service.get_stock(test_product_id)

    # Valid reservation
    success = service.reserve(test_product_id, 1)
    assert success is True

    updated_stock = service.get_stock(test_product_id)
    assert updated_stock.quantity == initial_stock.quantity - 1

    # Oversell protection: cannot reserve more than available
    oversell = service.reserve(test_product_id, updated_stock.quantity + 100)
    assert oversell is False

    # Negative reservation guard
    assert service.reserve(test_product_id, -1) is False
    assert service.reserve(test_product_id, 0) is False


def test_contract_reserve_variant(inventory_provider):
    """Reserving a specific variant decrements that variant's stock."""
    _, service, test_product_id = inventory_provider
    variants = service.find_variants(test_product_id)
    assert len(variants) > 0

    variant = variants[0]
    if variant.quantity < 2:
        service.adjust_stock(test_product_id, 5, "Restock variant", variant_id=variant.id)
        variant = next(v for v in service.find_variants(test_product_id) if v.id == variant.id)

    initial_qty = variant.quantity
    reserved = service.reserve(test_product_id, 1, variant_id=variant.id)
    assert reserved is True

    updated_var_stock = service.get_stock(test_product_id, variant_id=variant.id)
    assert updated_var_stock.quantity == initial_qty - 1


def test_contract_adjust_stock_bounds(inventory_provider):
    """Adjust stock delta must prevent negative resulting quantity."""
    _, service, test_product_id = inventory_provider
    current_stock = service.get_stock(test_product_id)
    assert current_stock is not None

    # Positive adjustment
    ok, status, prev, err = service.adjust_stock(test_product_id, 2, "Manual restock")
    assert ok is True
    assert status.quantity == prev + 2
    assert err is None

    # Illegal negative adjustment
    bad_delta = -(status.quantity + 10)
    failed, bad_status, prev2, err2 = service.adjust_stock(test_product_id, bad_delta, "Overdrawn")
    assert failed is False
    assert err2 is not None


def test_contract_create_order(inventory_provider):
    """create_order must create structured order back into store and return order_id."""
    _, service, test_product_id = inventory_provider
    order_data = {
        "line_items": [
            {
                "product_id": test_product_id,
                "variant_id": 9101234501,
                "quantity": 1,
                "price": 1450.00,
            }
        ],
        "customer": {
            "first_name": "Priya",
            "phone": "9876543210",
            "email": "customer@example.com",
        },
        "shipping_address": {
            "address1": "Flat 402, Indiranagar",
            "city": "Bengaluru",
            "zip": "560038",
        },
    }
    result = service.create_order(order_data)
    assert result is not None
    assert "order_id" in result
    assert len(str(result["order_id"])) > 0


def test_contract_reconcile_catalog(inventory_provider):
    """reconcile_catalog aligns catalog and returns status."""
    _, service, _ = inventory_provider
    summary = service.reconcile_catalog()
    assert summary.get("reconciled") is True
    assert summary.get("products_count", 0) >= 1


def test_contract_commerce_agent_reads_only_through_service(inventory_provider):
    """ConversationalCommerceAgent must read pricing and stock ONLY via the InventoryService."""
    provider_name, service, test_product_id = inventory_provider
    product = next(p for p in service.find_products("") if p.id == test_product_id)
    stock = service.get_stock(test_product_id)
    assert stock is not None and stock.quantity >= 0

    agent = ConversationalCommerceAgent()
    msg = IncomingMessage(
        message_id="msg-contract-01",
        customer_id="cust-contract-01",
        channel="whatsapp",
        text=f"How much is the {product.name}?",
    )
    action = agent.handle_message(msg, inventory=service)
    assert action.intent in (Intent.price_query, Intent.stock_query, Intent.order_request)
    assert str(int(product.price)) in action.response_text or f"{product.price:,.0f}" in action.response_text


def test_contract_get_stock_variant_size_and_color(inventory_provider):
    """StockStatus lookup by size and color filters down to the exact variant."""
    _, service, test_product_id = inventory_provider
    variants = service.find_variants(test_product_id)
    assert len(variants) > 0

    target = variants[0]
    if target.size and target.color:
        stock = service.get_stock(test_product_id, size=target.size, color=target.color)
        assert stock is not None
        assert stock.quantity == target.quantity
        assert stock.size == target.size
        assert stock.color == target.color


def test_contract_adjust_stock_variant(inventory_provider):
    """adjust_stock with variant_id adjusts the specific variant level."""
    _, service, test_product_id = inventory_provider
    variants = service.find_variants(test_product_id)
    assert len(variants) > 0

    target = variants[0]
    initial_qty = target.quantity

    # Positive adjustment
    ok, status, prev, err = service.adjust_stock(test_product_id, 3, "Restock variant", variant_id=target.id)
    assert ok is True
    assert status.quantity == prev + 3

    # Overdrawn negative adjustment
    bad_delta = -(status.quantity + 20)
    failed, bad_status, prev2, err2 = service.adjust_stock(test_product_id, bad_delta, "Overdrawn", variant_id=target.id)
    assert failed is False
    assert err2 is not None


def test_contract_reserve_variant_oversell_protection(inventory_provider):
    """Variant-level reservation rejects amounts exceeding variant stock."""
    _, service, test_product_id = inventory_provider
    variants = service.find_variants(test_product_id)
    assert len(variants) > 0

    target = variants[0]
    oversell = service.reserve(test_product_id, target.quantity + 999, variant_id=target.id)
    assert oversell is False


def test_contract_get_alerts(inventory_provider):
    """get_alerts returns valid alerts conforming to InventoryAlert schema."""
    _, service, _ = inventory_provider
    alerts = service.get_alerts()
    assert isinstance(alerts, list)
    for a in alerts:
        assert isinstance(a, InventoryAlert)
        assert a.product_id is not None
        assert a.type in ("low_stock", "oversold", "posted_but_out_of_stock")


def test_contract_get_all_products_with_stock(inventory_provider):
    """get_all_products_with_stock returns full catalog with stock metadata."""
    _, service, test_product_id = inventory_provider
    items = service.get_all_products_with_stock()
    assert len(items) >= 2
    assert any(item["product_id"] == test_product_id for item in items)
    for item in items:
        assert "product_id" in item
        assert "name" in item
        assert "price" in item
        assert "quantity" in item
        assert "in_stock" in item
        assert "low_stock" in item


def test_contract_commerce_agent_stock_check(inventory_provider):
    """ConversationalCommerceAgent answers stock query accurately using service."""
    _, service, test_product_id = inventory_provider
    product = next(p for p in service.find_products("") if p.id == test_product_id)
    agent = ConversationalCommerceAgent()

    msg = IncomingMessage(
        message_id="msg-contract-stock",
        customer_id="cust-contract-02",
        channel="instagram",
        text=f"Is the {product.name} available in stock?",
    )
    action = agent.handle_message(msg, inventory=service)
    assert action.intent in (Intent.stock_query, Intent.price_query, Intent.order_request)
    assert not action.escalate

