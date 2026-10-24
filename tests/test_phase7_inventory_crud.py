"""Focused contract coverage for catalog CRUD and CSV handling."""
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.routes_inventory import (
    InstagramPostedPayload,
    ProductCreatePayload,
    ProductUpdatePayload,
    archive_product,
    create_product,
    set_instagram_posted,
    update_product,
)
from db.base import Base
from db.inventory_models import InventoryAlertORM, InventoryAuditORM, InventoryItemORM, ProductORM
import db.agent_models  # noqa: F401
import db.conversation_models  # noqa: F401


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    yield db
    db.close()
    Base.metadata.drop_all(engine)


def payload(**overrides):
    values = dict(name="Silver Ring", price=1200, category="Rings", material="Silver",
                  description="Hand-finished silver ring", quantity=4)
    values.update(overrides)
    return ProductCreatePayload(**values)


def test_product_crud_audits_price_and_archives_without_deleting(session):
    created = create_product(payload(), None, session)
    product_id = created["product_id"]
    assert created["quantity"] == 4
    updated = update_product(product_id, ProductUpdatePayload(price=1500, low_stock_threshold=2), None, session)
    assert updated["price"] == 1500
    assert updated["low_stock_threshold"] == 2
    audit = session.query(InventoryAuditORM).one()
    assert (audit.field, audit.old_value, audit.new_value) == ("price", "1200.0", "1500.0")
    archive_product(product_id, None, session)
    product = session.query(ProductORM).filter_by(id=product_id).one()
    assert product.is_active is False
    assert session.query(InventoryItemORM).filter_by(product_id=product_id).count() == 1
    with pytest.raises(HTTPException) as missing:
        archive_product(product_id, None, session)
    assert missing.value.status_code == 404


def test_instagram_toggle_creates_and_resolves_out_of_stock_alert(session):
    product = create_product(payload(quantity=0), None, session)
    product_id = product["product_id"]
    result = set_instagram_posted(product_id, InstagramPostedPayload(posted_on_instagram=True), None, session)
    assert result["posted_on_instagram"] is True
    alert = session.query(InventoryAlertORM).filter_by(product_id=product_id).one()
    assert alert.type == "posted_but_out_of_stock" and alert.resolved is False
    set_instagram_posted(product_id, InstagramPostedPayload(posted_on_instagram=False), None, session)
    session.refresh(alert)
    assert alert.resolved is True and alert.resolved_at is not None


