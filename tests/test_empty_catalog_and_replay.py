"""Comprehensive replay test suite covering empty catalog, safety router, multi-turn flows, and tenant isolation."""
from __future__ import annotations

import json
from fastapi.testclient import TestClient
import pytest

from api.main import app
from core.config import settings
from core.schemas import CommerceDecision, CustomerFacingReply
from core.tenants import hash_api_key
from core.time import utcnow
from db.base import Base, SessionLocal, engine
from db.conversation_models import ConversationORM, MessageORM, OrderORM
from db.inventory_models import InventoryItemORM, ProductORM
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id


class FakeClaudeForReplay:
    def __init__(self):
        self.api_key = "fake-replay-key"
        self.model = "claude-replay"
        self.calls = []

    def generate_structured_output(self, prompt, response_model, system_prompt=None):
        self.calls.append({"prompt": prompt, "model": response_model.__name__})
        if response_model == CommerceDecision:
            return CommerceDecision(intent="catalog", confidence=0.9)
        if response_model == CustomerFacingReply:
            try:
                data = json.loads(prompt)
                return CustomerFacingReply(response_text=data.get("safe_template", "Safe reply"))
            except Exception:
                return CustomerFacingReply(response_text="Safe reply")
        return response_model()


@pytest.fixture(scope="module")
def replay_client():
    prev_token = settings.SELLER_API_TOKEN
    prev_mocks = settings.USE_MOCKS
    settings.SELLER_API_TOKEN = "test-replay-seller-token"
    settings.USE_MOCKS = False
    Base.metadata.create_all(bind=engine)

    fake_llm = FakeClaudeForReplay()
    with TestClient(app) as client:
        app.state.orchestrator.commerce.llm_client = fake_llm
        client.headers.update({
            "Authorization": "Bearer test-replay-seller-token",
            "X-Tenant-ID": "default",
        })
        yield client

    with SessionLocal() as db:
        db.query(MessageORM).delete()
        db.query(ConversationORM).delete()
        db.query(OrderORM).delete()
        db.query(InventoryItemORM).delete()
        db.query(ProductORM).delete()
        db.commit()
    settings.SELLER_API_TOKEN = prev_token
    settings.USE_MOCKS = prev_mocks


def test_empty_catalog_fails_closed_and_escalates(replay_client):
    """When tenant has 0 products, the commerce agent MUST fail closed and never invent catalog data."""
    tenant_id = "tenant-zero-prod"
    token = current_tenant_id.set(tenant_id)
    try:
        with SessionLocal() as db:
            # Ensure tenant exists and has 0 products
            if not db.query(TenantORM).filter_by(id=tenant_id).first():
                db.add(TenantORM(id=tenant_id, slug=tenant_id, name="Zero Store", api_key_hash=hash_api_key("test-token")))
            db.query(ProductORM).filter_by(tenant_id=tenant_id).delete()
            db.commit()

        # Inbound message asking about products
        res = replay_client.post(
            "/webhook/message",
            headers={"X-Tenant-ID": tenant_id},
            json={
                "message_id": "msg-zero-1",
                "customer_id": "web-zero-cust-0123456789abcdef0123456789abcdef",
                "channel": "website",
                "text": "Do you have any items in stock? What are your prices?",
                "timestamp": utcnow().isoformat(),
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        action = data["action"]

        # Rule 3 Verification: Fail closed, immediately reply store hasn't listed products, escalate
        assert action["escalate"] is True
        assert "Store has no active products in catalog." in action["escalation_reason"]
        assert "hasn't listed any products yet" in action["response_text"].lower()
        assert action["product_id"] is None
        assert action["confidence"] == 1.0

        # Verify conversation record in database
        with SessionLocal() as db:
            conv = db.query(ConversationORM).filter_by(id=data["conversation_id"]).one()
            assert conv.escalated_at is not None
            assert conv.escalation_reason == "Store has no active products in catalog."
    finally:
        current_tenant_id.reset(token)


def test_empty_catalog_api_contracts_and_readiness(replay_client):
    """Rule 4: GET /inventory returns 200 [], stats return 200 with 0s, /health/ready warns catalog_empty."""
    tenant_id = "tenant-zero-api"
    api_key = "test-zero-key"
    token = current_tenant_id.set(tenant_id)
    try:
        with SessionLocal() as db:
            existing = db.query(TenantORM).filter_by(id=tenant_id).first()
            if not existing:
                db.add(TenantORM(id=tenant_id, slug=tenant_id, name="Zero Store API", api_key_hash=hash_api_key(api_key)))
            else:
                existing.api_key_hash = hash_api_key(api_key)
            db.query(ProductORM).filter_by(tenant_id=tenant_id).delete()
            db.commit()

        headers = {
            "X-Tenant-ID": tenant_id,
            "Authorization": f"Bearer {api_key}",
        }

        # 1. GET /inventory returns 200 with empty list
        inv_res = replay_client.get("/inventory", headers=headers)
        assert inv_res.status_code == 200
        assert inv_res.json() == []

        # 2. GET /analytics/overview returns 200 with zeros
        over_res = replay_client.get("/analytics/overview", headers=headers)
        assert over_res.status_code == 200
        stats = over_res.json()
        assert stats["catalog_items"] == 0
        assert stats["low_stock_items"] == 0
        assert stats["revenue_from_dms"] == 0

        # 3. GET /analytics/dashboard returns 200 with zeros
        dash_res = replay_client.get("/analytics/dashboard", headers=headers)
        assert dash_res.status_code == 200

        # 4. GET /health/ready reports catalog_empty warning
        ready_res = replay_client.get("/health/ready", headers=headers)
        assert ready_res.status_code == 200
        body = ready_res.json()
        assert body["warnings"].get("catalog_empty") is True
    finally:
        current_tenant_id.reset(token)


def test_active_catalog_and_grounded_responses(replay_client):
    """Store with active products provides verified facts and price without hallucination."""
    tenant_id = "tenant-with-products"
    api_key = "test-active-key"
    token = current_tenant_id.set(tenant_id)
    try:
        with SessionLocal() as db:
            existing = db.query(TenantORM).filter_by(id=tenant_id).first()
            if not existing:
                db.add(TenantORM(id=tenant_id, slug=tenant_id, name="Active Pottery", api_key_hash=hash_api_key(api_key)))
            db.query(InventoryItemORM).filter_by(tenant_id=tenant_id).delete()
            db.query(ProductORM).filter_by(tenant_id=tenant_id).delete()
            prod = ProductORM(
                tenant_id=tenant_id,
                id="prod-ceramic-mug",
                name="Handcrafted Ceramic Mug",
                price=650.0,
                category="Pottery",
                material="Stoneware Clay",
                description="Artisan wheel-thrown coffee mug with matte speckled glaze.",
                is_active=True,
            )
            inv = InventoryItemORM(
                tenant_id=tenant_id,
                product_id="prod-ceramic-mug",
                quantity=5,
                low_stock_threshold=2,
            )
            db.add_all([prod, inv])
            db.commit()

        # Inbound price inquiry
        res = replay_client.post(
            "/webhook/message",
            headers={"X-Tenant-ID": tenant_id},
            json={
                "message_id": "msg-active-1",
                "customer_id": "web-active-cust-0123456789abcdef0123456789abcdef",
                "channel": "website",
                "text": "What is the price of the Handcrafted Ceramic Mug?",
                "timestamp": utcnow().isoformat(),
            },
        )
        assert res.status_code == 200
        action = res.json()["action"]
        assert action["escalate"] is False
        assert action["product_id"] == "prod-ceramic-mug"
        assert "650" in action["response_text"]
        assert "Handcrafted Ceramic Mug" in action["response_text"]
    finally:
        current_tenant_id.reset(token)


def test_unknown_product_inquiry_with_active_catalog_offers_seller_connect(replay_client):
    """When a customer asks for a product not in the active catalog, state not found and offer seller connect."""
    tenant_id = "tenant-with-products"
    token = current_tenant_id.set(tenant_id)
    try:
        # Inquire about something not in catalog
        res = replay_client.post(
            "/webhook/message",
            headers={"X-Tenant-ID": tenant_id},
            json={
                "message_id": "msg-unknown-item-1",
                "customer_id": "web-unknown-cust-0123456789abcdef0123456789abcdef",
                "channel": "website",
                "text": "Do you have leather jackets in stock?",
                "timestamp": utcnow().isoformat(),
            },
        )
        assert res.status_code == 200
        action = res.json()["action"]
        # Must not pretend to have it or invent items
        assert "leather jackets" in action["response_text"].lower()
        assert "don't currently have" in action["response_text"].lower() or "not in our collection" in action["response_text"].lower()
        assert "connect you" in action["response_text"].lower()
        assert action["product_id"] is None
    finally:
        current_tenant_id.reset(token)


def test_tenant_data_isolation_between_empty_and_active_stores(replay_client):
    """Tenant A with 0 products and Tenant B with active products are strictly isolated."""
    tenant_a = "tenant-empty-a"
    tenant_b = "tenant-active-b"

    token = current_tenant_id.set(tenant_b)
    try:
        with SessionLocal() as db:
            if not db.query(TenantORM).filter_by(id=tenant_a).first():
                db.add(TenantORM(id=tenant_a, slug=tenant_a, name="Store A"))
            if not db.query(TenantORM).filter_by(id=tenant_b).first():
                db.add(TenantORM(id=tenant_b, slug=tenant_b, name="Store B"))
            db.query(ProductORM).filter_by(tenant_id=tenant_b).delete()
            db.add(ProductORM(
                tenant_id=tenant_b,
                id="prod-silk-scarf",
                name="Pure Silk Scarf",
                price=1200.0,
                category="Apparel",
                material="100% Mulberry Silk",
                description="Luxurious pure mulberry silk scarf.",
                is_active=True,
            ))
            db.commit()
    finally:
        current_tenant_id.reset(token)

    # 1. Tenant A asks about Silk Scarf -> Must fail closed because Tenant A has 0 products
    res_a = replay_client.post(
        "/webhook/message",
        headers={"X-Tenant-ID": tenant_a},
        json={
            "message_id": "msg-iso-a",
            "customer_id": "web-iso-a-0123456789abcdef0123456789abcdef",
            "channel": "website",
            "text": "Do you have the Pure Silk Scarf?",
            "timestamp": utcnow().isoformat(),
        },
    )
    assert res_a.status_code == 200
    assert "hasn't listed any products yet" in res_a.json()["action"]["response_text"].lower()
    assert res_a.json()["action"]["escalate"] is True

    # 2. Tenant B asks about Silk Scarf -> Finds the product grounded in Tenant B's catalog
    res_b = replay_client.post(
        "/webhook/message",
        headers={"X-Tenant-ID": tenant_b},
        json={
            "message_id": "msg-iso-b",
            "customer_id": "web-iso-b-0123456789abcdef0123456789abcdef",
            "channel": "website",
            "text": "Do you have the Pure Silk Scarf?",
            "timestamp": utcnow().isoformat(),
        },
    )
    assert res_b.status_code == 200
    assert res_b.json()["action"]["product_id"] == "prod-silk-scarf"
    assert "Pure Silk Scarf" in res_b.json()["action"]["response_text"]


def test_safe_limiter_and_rate_keys():
    """Verify SafeLimiter decorator and key functions."""
    from unittest.mock import MagicMock
    from core.rate_limit import get_session_rate_key, get_tenant_rate_key, limiter

    # Rate key checks
    mock_req = MagicMock()
    mock_req.state.rate_session_id = "session-123"
    assert "session-123" in get_session_rate_key(mock_req)

    mock_req_no_session = MagicMock()
    mock_req_no_session.state = MagicMock(spec=[])
    assert "missing-session" in get_session_rate_key(mock_req_no_session)

    token = current_tenant_id.set("tenant-limiter")
    try:
        assert get_tenant_rate_key(mock_req) == "tenant:tenant-limiter"
    finally:
        current_tenant_id.reset(token)

    # SafeLimiter sync wrapper without Request object passed
    @limiter.limit("5/minute")
    def sync_sample(request=None, a=0, b=0):
        return a + b

    assert sync_sample(request=None, a=3, b=4) == 7

    # SafeLimiter async wrapper without Request object passed
    import asyncio

    @limiter.limit("5/minute")
    async def async_sample(request=None, x=0):
        return x * 2

    assert asyncio.run(async_sample(request=None, x=21)) == 42


def test_s3_storage_operations_and_error_handling():
    """Verify S3ObjectStorage upload, read, signed_url, and error handling."""
    from unittest.mock import MagicMock
    from core.storage import S3ObjectStorage, ObjectStorageUnavailable

    # 1. Unconfigured
    storage = S3ObjectStorage()
    prev_bucket = settings.S3_BUCKET
    settings.S3_BUCKET = ""
    try:
        assert storage.configured is False
        with pytest.raises(ObjectStorageUnavailable):
            storage._s3()
    finally:
        settings.S3_BUCKET = prev_bucket

    # 2. URI parsing
    settings.S3_BUCKET = "my-test-bucket"
    token = current_tenant_id.set("tenant-test")
    try:
        with pytest.raises(ObjectStorageUnavailable):
            storage._parse_uri("https://not-s3.com/file.png")

        b, k = storage._parse_uri("s3://my-test-bucket/tenant-test/products/image.png")
        assert b == "my-test-bucket"
        assert k == "tenant-test/products/image.png"

        # 3. Mock S3 client operations
        mock_s3 = MagicMock()
        mock_s3.get_object.return_value = {
            "Body": MagicMock(read=lambda: b"fake-image-bytes"),
            "ContentType": "image/png",
        }
        mock_s3.generate_presigned_url.return_value = "https://presigned.url/image.png"

        mock_storage = S3ObjectStorage(client=mock_s3)
        uri = mock_storage.upload(b"content", ".png", "image/png")
        assert uri.startswith("s3://my-test-bucket/tenant-test/products/")

        content, ctype = mock_storage.read(uri)
        assert content == b"fake-image-bytes"
        assert ctype == "image/png"

        url = mock_storage.signed_url(uri)
        assert url == "https://presigned.url/image.png"
    finally:
        current_tenant_id.reset(token)
        settings.S3_BUCKET = prev_bucket

    # 4. Error branches
    failing_s3 = MagicMock()
    failing_s3.put_object.side_effect = RuntimeError("AWS Put Error")
    failing_s3.get_object.side_effect = RuntimeError("AWS Get Error")
    failing_s3.generate_presigned_url.side_effect = RuntimeError("AWS Sign Error")

    err_storage = S3ObjectStorage(client=failing_s3)
    settings.S3_BUCKET = "test-bucket"
    token_err = current_tenant_id.set("tenant-err")
    try:
        with pytest.raises(ObjectStorageUnavailable):
            err_storage.upload(b"bytes", ".jpg", "image/jpeg")
        with pytest.raises(ObjectStorageUnavailable):
            err_storage.read("s3://test-bucket/tenant-err/item.jpg")
        with pytest.raises(ObjectStorageUnavailable):
            err_storage.signed_url("s3://test-bucket/tenant-err/item.jpg")
    finally:
        current_tenant_id.reset(token_err)
        settings.S3_BUCKET = prev_bucket


def test_razorpay_subscriptions_and_signatures(monkeypatch):
    """Verify Razorpay subscription flows, signature verification, and error branches."""
    from unittest.mock import MagicMock
    from core.payments import RazorpayGateway, PaymentProviderError

    gateway = RazorpayGateway()
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "rzp_test_secret")
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "rzp_webhook_secret")

    # 1. Mock mode
    monkeypatch.setattr(settings, "USE_MOCKS", True)
    sub_mock = gateway.create_subscription(plan_id="plan_pro_monthly", notes={"tenant": "t1"})
    assert sub_mock["status"] == "created"
    assert sub_mock["plan_id"] == "plan_pro_monthly"
    assert sub_mock["notes"]["tenant"] == "t1"

    # 2. Live mode with mocked httpx calls
    monkeypatch.setattr(settings, "USE_MOCKS", False)

    mock_resp_create = MagicMock()
    mock_resp_create.raise_for_status = lambda: None
    mock_resp_create.json.return_value = {"id": "sub_live_123", "status": "created"}

    monkeypatch.setattr("httpx.post", lambda *a, **kw: mock_resp_create)
    sub_live = gateway.create_subscription(plan_id="plan_starter", notes={"tenant": "t2"})
    assert sub_live["id"] == "sub_live_123"

    mock_resp_fetch = MagicMock()
    mock_resp_fetch.raise_for_status = lambda: None
    mock_resp_fetch.json.return_value = {"id": "sub_live_123", "status": "active", "plan_id": "plan_starter"}

    monkeypatch.setattr("httpx.get", lambda *a, **kw: mock_resp_fetch)
    sub_fetched = gateway.fetch_subscription("sub_live_123")
    assert sub_fetched["status"] == "active"

    mock_resp_cancel = MagicMock()
    mock_resp_cancel.raise_for_status = lambda: None
    mock_resp_cancel.json.return_value = {"id": "sub_live_123", "status": "cancelled"}

    monkeypatch.setattr("httpx.post", lambda *a, **kw: mock_resp_cancel)
    sub_cancelled = gateway.cancel_subscription("sub_live_123", cancel_at_cycle_end=False)
    assert sub_cancelled["status"] == "cancelled"

    # 3. Signature verification
    import hmac
    import hashlib

    order_id = "order_test_999"
    payment_id = "pay_test_888"
    valid_sig = hmac.new(
        b"rzp_test_secret",
        f"{order_id}|{payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    assert gateway.verify_checkout_signature(
        order_id=order_id,
        payment_id=payment_id,
        signature=valid_sig,
    ) is True

    assert gateway.verify_checkout_signature(
        order_id=order_id,
        payment_id=payment_id,
        signature="invalid_signature",
    ) is False

    valid_wh_sig = hmac.new(
        b"rzp_webhook_secret",
        b"payload-bytes",
        hashlib.sha256,
    ).hexdigest()
    assert gateway.verify_webhook_signature(b"payload-bytes", valid_wh_sig) is True
    assert gateway.verify_webhook_signature(b"payload-bytes", "bad-sig") is False


def test_webhook_queue_in_memory_and_dlq(monkeypatch):
    """Verify in-memory WebhookQueue retry backoff, DLQ exhaustion, replay, and purge."""
    from core.queue import RedisWebhookQueue, WebhookJob

    # Force the in-memory backend. The module-scoped replay_client fixture leaves
    # USE_MOCKS False, so without this the queue connects to a real Redis when one
    # happens to be running locally and these in-memory assertions no longer apply.
    monkeypatch.setattr(settings, "USE_MOCKS", True)

    queue = RedisWebhookQueue()
    queue.reset_for_tests()

    # 1. Enqueue & Dequeue
    job = WebhookJob(
        job_id="job-101",
        tenant_id="tenant-q",
        event_type="test_event",
        payload={"k": "v"},
        max_retries=2,
    )
    queue.enqueue(job)
    dq_job = queue.dequeue()
    assert dq_job is not None
    assert dq_job.job_id == "job-101"

    # 2. Retry attempt 1 -> delayed
    retry_ok = queue.retry(dq_job, error="First timeout")
    assert retry_ok is True
    assert dq_job.attempts == 1

    # Before available_at expires, dequeue should return None
    assert queue.dequeue() is None

    # Simulate time forward by updating available_at
    queue._mem_delayed[0] = (0, queue._mem_delayed[0][1])
    promoted_job = queue.dequeue()
    assert promoted_job is not None
    assert promoted_job.attempts == 1

    # 3. Retry attempt 2 -> exceeds max_retries=2 -> moved to DLQ
    exhausted = queue.retry(promoted_job, error="Second fatal error")
    assert exhausted is False
    assert len(queue._mem_dlq) == 1
    assert queue.get_dlq("job-101") is not None

    dlq_list = queue.list_dlq(limit=10, offset=0)
    assert len(dlq_list) == 1
    assert dlq_list[0]["job_id"] == "job-101"

    # 4. Replay from DLQ
    assert queue.replay_dlq("job-nonexistent") is False
    assert queue.replay_dlq("job-101") is True
    assert len(queue._mem_dlq) == 0

    replayed_job = queue.dequeue()
    assert replayed_job is not None
    assert replayed_job.job_id == "job-101"
    assert replayed_job.attempts == 0

    # 5. Send directly to DLQ and test replay_all_dlq and purge_dlq
    replayed_job.attempts = 5
    queue._send_to_dlq(replayed_job)
    assert len(queue._mem_dlq) == 1

    replayed_count = queue.replay_all_dlq()
    assert replayed_count == 1
    assert len(queue._mem_dlq) == 0

    # Send again to test purge
    replayed_job.attempts = 5
    queue._send_to_dlq(replayed_job)
    assert len(queue._mem_dlq) == 1
    queue.purge_dlq()
    assert len(queue._mem_dlq) == 0



