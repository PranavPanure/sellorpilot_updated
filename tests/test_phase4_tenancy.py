"""Phase 4 regression coverage for tenant boundaries and object namespaces."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from db.base import Base
from db.inventory_models import ProductORM
from db.tenant_scope import current_tenant_id


def test_orm_reads_are_isolated_and_cross_tenant_writes_are_rejected():
    import db.conversation_models  # noqa: F401
    import db.inventory_models  # noqa: F401
    import db.agent_models  # noqa: F401
    import db.security_models  # noqa: F401
    import db.tenant_models  # noqa: F401

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        token = current_tenant_id.set("tenant-a")
        db.add(
            ProductORM(
                id="shared-sku",
                name="A product",
                price=10,
                category="x",
                material="x",
                description="x",
            )
        )
        db.commit()
        current_tenant_id.reset(token)

        token_b = current_tenant_id.set("tenant-b")
        try:
            assert db.query(ProductORM).filter_by(id="shared-sku").first() is None
            with pytest.raises(ValueError, match="Tenant-scoped data"):
                db.add(
                    ProductORM(
                        tenant_id="tenant-a",
                        id="stolen",
                        name="x",
                        price=10,
                        category="x",
                        material="x",
                        description="x",
                    )
                )
                db.flush()
            db.rollback()
        finally:
            current_tenant_id.reset(token_b)
    engine.dispose()


def test_object_storage_rejects_cross_tenant_keys(monkeypatch):
    from core.config import settings
    from core.storage import ObjectStorageUnavailable, S3ObjectStorage

    monkeypatch.setattr(settings, "S3_BUCKET", "sellerpilot-test")
    token = current_tenant_id.set("tenant-a")
    try:
        with pytest.raises(ObjectStorageUnavailable):
            S3ObjectStorage._parse_uri("s3://sellerpilot-test/tenant-b/products/image.jpg")
        assert S3ObjectStorage._parse_uri("s3://sellerpilot-test/tenant-a/products/image.jpg")[
            1
        ].startswith("tenant-a/")
    finally:
        current_tenant_id.reset(token)


def test_object_storage_round_trip_uses_tenant_key_and_signed_url(monkeypatch):
    from core.config import settings
    from core.storage import S3ObjectStorage

    class Body:
        def read(self):
            return b"image-bytes"

    class FakeS3:
        uploaded = None

        def put_object(self, **kwargs):
            self.uploaded = kwargs

        def get_object(self, **kwargs):
            return {"Body": Body(), "ContentType": "image/jpeg"}

        def generate_presigned_url(self, operation, Params, ExpiresIn):
            return f"https://storage.invalid/{Params['Key']}?expires={ExpiresIn}"

    monkeypatch.setattr(settings, "S3_BUCKET", "sellerpilot-test")
    token = current_tenant_id.set("tenant-a")
    try:
        client = FakeS3()
        storage = S3ObjectStorage(client)
        uri = storage.upload(b"image-bytes", ".jpg", "image/jpeg")
        assert client.uploaded["Key"].startswith("tenant-a/products/")
        assert storage.read(uri) == (b"image-bytes", "image/jpeg")
        assert storage.signed_url(uri).startswith("https://storage.invalid/tenant-a/products/")
    finally:
        current_tenant_id.reset(token)


def test_product_search_returns_matching_products_from_sql_candidates():
    from agents.inventory.service import SQLiteInventoryService

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    def factory():
        return Session(engine)

    token = current_tenant_id.set("tenant-a")
    try:
        with factory() as db:
            db.add_all(
                [
                    ProductORM(
                        id="linen-shirt",
                        name="Linen shirt",
                        price=50,
                        category="apparel",
                        material="linen",
                        description="Soft summer layer",
                    ),
                    ProductORM(
                        id="silver-ring",
                        name="Silver ring",
                        price=30,
                        category="jewelry",
                        material="silver",
                        description="Handmade band",
                    ),
                ]
            )
            db.commit()
        results = SQLiteInventoryService(factory).find_products("linen shirt")
        assert [row.id for row in results] == ["linen-shirt"]
    finally:
        current_tenant_id.reset(token)
        engine.dispose()


def test_privacy_export_and_erasure_stay_inside_the_active_tenant():
    from api.routes_privacy import erase_customer_data, export_customer_data
    from db.conversation_models import ConversationORM, MessageORM, OrderORM

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    token = current_tenant_id.set("tenant-a")
    try:
        with Session(engine) as db:
            conversation = ConversationORM(customer_id="customer-1", channel="website")
            order = OrderORM(
                order_id="ord-tenant-a",
                customer_id="customer-1",
                product_id="sku-a",
                product_name="Product",
                quantity=1,
                unit_price=100,
                status="paid",
                customer_name="Customer",
                customer_phone="9999999999",
            )
            db.add(conversation)
            db.flush()
            db.add(
                MessageORM(
                    conversation_id=conversation.id,
                    message_id="msg-1",
                    sender="customer",
                    text="Hi",
                )
            )
            db.add(order)
            db.commit()
            assert len(export_customer_data(db, "customer-1")["conversations"]) == 1
            result = erase_customer_data(db, "customer-1")
            assert result == {"deleted": True, "conversations_removed": 1, "orders_anonymized": 1}
            assert db.query(ConversationORM).count() == 0
            retained = db.query(OrderORM).one()
            assert retained.status == "paid"
            assert retained.customer_phone is None
    finally:
        current_tenant_id.reset(token)
        engine.dispose()


def test_tenant_settings_and_customer_pii_are_encrypted_at_rest(monkeypatch):
    from cryptography.fernet import Fernet
    from sqlalchemy import text
    from core.config import settings
    from core.tenants import decrypt_tenant_settings, encrypt_tenant_settings
    from db.conversation_models import OrderORM
    from db.tenant_models import TenantORM

    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "TENANT_ENCRYPTION_KEY", key)
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEY", key)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        encrypted_settings = encrypt_tenant_settings({"RAZORPAY_KEY_SECRET": "tenant-secret"})
        db.add(
            TenantORM(
                id="tenant-encrypted",
                slug="tenant-encrypted",
                name="Encrypted",
                encrypted_settings=encrypted_settings,
            )
        )
        db.add(
            OrderORM(
                order_id="encrypted-order",
                customer_id="customer",
                product_id="sku",
                product_name="Item",
                quantity=1,
                unit_price=10,
                status="paid",
                customer_phone="9999999999",
            )
        )
        db.commit()
        assert decrypt_tenant_settings(db.query(TenantORM).one().encrypted_settings) == {
            "RAZORPAY_KEY_SECRET": "tenant-secret"
        }
        assert db.query(OrderORM).one().customer_phone == "9999999999"
        raw_phone = db.execute(text("SELECT customer_phone FROM orders")).scalar_one()
        assert raw_phone != "9999999999" and raw_phone.startswith("gAAAA")
    engine.dispose()


def test_production_tenant_settings_allow_only_non_secret_platform_defaults(monkeypatch):
    from core.config import settings
    from core.tenants import current_tenant_settings, tenant_setting

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "STORE_CURRENCY", "INR")
    monkeypatch.setattr(settings, "META_ACCESS_TOKEN", "platform-secret")
    monkeypatch.setattr(settings, "META_GRAPH_API_VERSION", "v26.0")
    token = current_tenant_settings.set({})
    try:
        assert tenant_setting("STORE_CURRENCY") == "INR"
        assert tenant_setting("META_GRAPH_API_VERSION") == "v26.0"
        assert tenant_setting("META_ACCESS_TOKEN") == ""
    finally:
        current_tenant_settings.reset(token)


def test_graph_api_url_uses_tenant_version_then_platform_default(monkeypatch):
    from core.config import settings
    from core.meta import MetaCloudAPI
    from core.tenants import current_tenant_settings

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "META_GRAPH_API_VERSION", "v26.0")
    token = current_tenant_settings.set({"META_GRAPH_API_VERSION": "v21.0"})
    try:
        assert (
            MetaCloudAPI._graph_url("page/messages")
            == "https://graph.facebook.com/v21.0/page/messages"
        )
    finally:
        current_tenant_settings.reset(token)
    token = current_tenant_settings.set({})
    try:
        assert (
            MetaCloudAPI._graph_url("page/messages")
            == "https://graph.facebook.com/v26.0/page/messages"
        )
    finally:
        current_tenant_settings.reset(token)


def test_tenant_settings_cache_reuses_decryption_and_invalidates_on_write(monkeypatch):
    from cryptography.fernet import Fernet
    from core.config import settings
    from core.tenants import (
        cached_tenant_settings,
        decrypt_tenant_settings,
        encrypt_tenant_settings,
        invalidate_tenant_settings_cache,
    )
    from core.time import utcnow
    from db.tenant_models import TenantORM

    monkeypatch.setattr(settings, "TENANT_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr("db.base.SessionLocal", sessions)
    with sessions() as db:
        db.add(
            TenantORM(
                id="cache-tenant",
                slug="cache-tenant",
                name="Cache Tenant",
                encrypted_settings=encrypt_tenant_settings({"STORE_NAME": "First"}),
            )
        )
        db.commit()

    decrypt_calls = []

    def counted_decrypt(value):
        decrypt_calls.append(value)
        return decrypt_tenant_settings(value)

    monkeypatch.setattr("core.tenants.decrypt_tenant_settings", counted_decrypt)
    invalidate_tenant_settings_cache("cache-tenant")
    try:
        assert cached_tenant_settings("cache-tenant") == {"STORE_NAME": "First"}
        assert cached_tenant_settings("cache-tenant") == {"STORE_NAME": "First"}
        assert len(decrypt_calls) == 1
        with sessions() as db:
            tenant = db.query(TenantORM).filter_by(id="cache-tenant").one()
            tenant.encrypted_settings = encrypt_tenant_settings({"STORE_NAME": "Updated"})
            tenant.updated_at = utcnow()
            db.commit()
        invalidate_tenant_settings_cache("cache-tenant")
        assert cached_tenant_settings("cache-tenant") == {"STORE_NAME": "Updated"}
        assert len(decrypt_calls) == 2
    finally:
        invalidate_tenant_settings_cache("cache-tenant")
        engine.dispose()
