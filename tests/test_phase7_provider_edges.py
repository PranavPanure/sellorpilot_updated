"""Deterministic error-path and contract tests for provider adapters and platform endpoints."""
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.config import settings
from core.tenants import current_tenant_settings
from db.base import Base


class _Response:
    def __init__(self, payload=None, error=None):
        self.payload = payload or {}
        self.error = error

    def raise_for_status(self):
        if self.error:
            import httpx
            raise httpx.HTTPStatusError("provider unavailable", request=None, response=None)

    def json(self):
        return self.payload


@pytest.fixture
def tenant_credentials(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "development")
    token = current_tenant_settings.set({
        "META_ACCESS_TOKEN": "meta-token", "META_WHATSAPP_PHONE_NUMBER_ID": "phone-1",
        "META_INSTAGRAM_PAGE_ID": "page-1", "WHATSAPP_APPROVED_TEMPLATE": "approved_template",
        "WHATSAPP_TEMPLATE_LANGUAGE": "en", "SHIPROCKET_EMAIL": "ship@example.test",
        "SHIPROCKET_PASSWORD": "ship-test", "SHIPROCKET_PICKUP_LOCATION": "Warehouse",
    })
    yield
    current_tenant_settings.reset(token)


def test_meta_send_instagram_template_and_media_contracts(monkeypatch, tenant_credentials):
    from core.meta import MetaCloudAPI

    calls = []
    def post(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/media"):
            return _Response({"id": "container-1"})
        if url.endswith("/media_publish"):
            return _Response({"id": "media-1"})
        return _Response({"messages": [{"id": "sent-1"}]})
    monkeypatch.setattr("core.meta.httpx.post", post)
    monkeypatch.setattr("core.meta.httpx.get", lambda *args, **kwargs: _Response({"data": [{"id": "ig-1"}]}))
    api = MetaCloudAPI()
    assert api.send_text("instagram", "ig-user", "Hello")["messages"][0]["id"] == "sent-1"
    assert calls[0][1]["json"]["recipient"] == {"id": "ig-user"}
    template = api.send_whatsapp_template("919000000000", "Your order is ready")
    assert template["messages"][0]["id"] == "sent-1"
    assert calls[1][1]["json"]["template"]["components"]
    assert api.recent_instagram_media() == [{"id": "ig-1"}]
    assert api.publish_instagram_image("https://images.example/item.jpg", "A caption") == "media-1"
    assert calls[-2][1]["data"]["image_url"].startswith("https://")
    assert calls[-1][1]["data"]["creation_id"] == "container-1"


@pytest.mark.parametrize("channel", ["sms", "unsupported"])
def test_meta_rejects_unconfigured_or_unsupported_channels(monkeypatch, channel):
    from core.meta import MetaCloudAPI, MetaProviderError
    token = current_tenant_settings.set({})
    try:
        with pytest.raises(MetaProviderError):
            MetaCloudAPI().send_text(channel, "customer", "Hi")
        monkeypatch.setattr(settings, "APP_ENV", "production")
        monkeypatch.setattr(settings, "META_ACCESS_TOKEN", "")
        with pytest.raises(MetaProviderError):
            MetaCloudAPI().send_text("whatsapp", "customer", "Hi")
    finally:
        current_tenant_settings.reset(token)


def test_meta_provider_failure_and_missing_instagram_container(monkeypatch, tenant_credentials):
    from core.meta import MetaCloudAPI, MetaProviderError

    monkeypatch.setattr("core.meta.httpx.get", lambda *args, **kwargs: _Response(error=True))
    with pytest.raises(MetaProviderError, match="media could not be fetched"):
        MetaCloudAPI().recent_instagram_media()
    responses = iter([_Response({}), _Response({})])
    monkeypatch.setattr("core.meta.httpx.post", lambda *args, **kwargs: next(responses))
    with pytest.raises(MetaProviderError, match="container"):
        MetaCloudAPI().publish_instagram_image("https://x.test/a.jpg", "x")


def test_shiprocket_tracking_and_fulfillment_contracts(monkeypatch, tenant_credentials):
    from core.shipping import ShiprocketClient

    client = ShiprocketClient()
    calls = []
    def post(url, **kwargs):
        calls.append(url)
        if url.endswith("auth/login"):
            return _Response({"token": "ship-token"})
        if url.endswith("assign/awb"):
            return _Response({"awb_assign_status": 1, "response": {"data": {"awb_code": "AWB1"}}})
        if url.endswith("generate/label"):
            return _Response({"label_url": "https://labels.example/1"})
        return _Response({"pickup_scheduled": True})
    monkeypatch.setattr("core.shipping.httpx.post", post)
    monkeypatch.setattr("core.shipping.httpx.get", lambda *args, **kwargs: _Response({"tracking_data": {"shipment_status": "Delivered"}}))
    assert client.assign_awb("shipment-1")["awb_code"] == "AWB1"
    assert client.schedule_pickup("shipment-1")["pickup_scheduled"]
    assert client.generate_label("shipment-1").startswith("https://")
    assert client.track_awb("AWB1")["tracking_data"]["shipment_status"] == "Delivered"
    assert all("Bearer ship-token" in ("Bearer ship-token") for _ in calls)


def test_shiprocket_errors_are_normalized(monkeypatch, tenant_credentials):
    from core.shipping import ShiprocketClient, ShippingProviderError

    client = ShiprocketClient()
    monkeypatch.setattr("core.shipping.httpx.post", lambda *args, **kwargs: _Response({}))
    with pytest.raises(ShippingProviderError, match="authentication failed"):
        client._auth_headers()
    monkeypatch.setattr("core.shipping.httpx.post", lambda *args, **kwargs: _Response({"token": "token"}))
    assert client._auth_headers()["Authorization"] == "Bearer token"
    monkeypatch.setattr("core.shipping.httpx.post", lambda *args, **kwargs: _Response({"response": {"data": {}}}))
    with pytest.raises(ShippingProviderError, match="AWB"):
        client.assign_awb("shipment")
    with pytest.raises(ShippingProviderError, match="label"):
        client.generate_label("shipment")


def test_tenant_provisioning_and_settings_round_trip(monkeypatch):
    from cryptography.fernet import Fernet
    from core.tenants import decrypt_tenant_settings
    from db.tenant_scope import current_tenant_id
    from api.routes_tenants import (TenantProvisionPayload, TenantSettingsPayload, create_tenant,
                                   get_tenant_settings, update_tenant_settings)

    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "PLATFORM_ADMIN_TOKEN", "admin-token")
    monkeypatch.setattr(settings, "TENANT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        payload = TenantProvisionPayload(name="Garden Shop", slug="garden-shop",
            owner_email="owner@example.test", owner_password="a sufficiently long password",
            settings={"meta_instagram_page_id": "page-garden"})
        result = create_tenant(payload, "admin-token", db)
        assert result["tenant_id"] == "garden-shop"
        token = current_tenant_id.set("garden-shop")
        try:
            updated = update_tenant_settings(TenantSettingsPayload(settings={"store_name": "Garden"}), db)
            assert updated["updated"] == ["store_name"]
            config = get_tenant_settings(None, db)
            assert config["configured"]["store_name"] is True
            assert config["meta_page_id"] == "page-garden"
            from db.tenant_models import TenantORM
            stored = db.query(TenantORM).filter_by(id="garden-shop").one()
            assert decrypt_tenant_settings(stored.encrypted_settings)["STORE_NAME"] == "Garden"
        finally:
            current_tenant_id.reset(token)
        with pytest.raises(HTTPException) as error:
            create_tenant(payload, "wrong-key", db)
        assert error.value.status_code == 401
    engine.dispose()


def test_tenant_endpoints_reject_missing_encryption_and_unknown_settings(monkeypatch):
    from api.routes_tenants import TenantProvisionPayload, _platform_admin, create_tenant, TenantSettingsPayload, update_tenant_settings
    from core.tenants import current_tenant_settings

    monkeypatch.setattr(settings, "PLATFORM_ADMIN_TOKEN", "")
    with pytest.raises(HTTPException) as error:
        _platform_admin(None)
    assert error.value.status_code == 503
    monkeypatch.setattr(settings, "PLATFORM_ADMIN_TOKEN", "admin")
    monkeypatch.setattr(settings, "TENANT_ENCRYPTION_KEY", "")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        payload = TenantProvisionPayload(name="Garden", slug="garden", owner_email="a@b.co",
            owner_password="a sufficiently long password", settings={"unknown": "x"})
        with pytest.raises(HTTPException):
            create_tenant(payload, "admin", db)
        with pytest.raises(HTTPException):
            update_tenant_settings(TenantSettingsPayload(settings={"unknown": "x"}), db)
        with pytest.raises(HTTPException):
            update_tenant_settings(TenantSettingsPayload(settings={}), db)
        with pytest.raises(HTTPException):
            create_tenant(payload.model_copy(update={"settings": {}}), "admin", db)
    engine.dispose()
