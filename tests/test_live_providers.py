"""Provider boundary tests; all network calls are intentionally mocked/offline."""

import hashlib
import hmac
import json

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from core.config import settings
from core.llm import ClaudeClient, LLMUnavailableError
from core.meta import MetaCloudAPI
from core.payments import RazorpayGateway
from core.shipping import ShiprocketClient
from api.main import check_llm
from core.llm import claude_client
from core.schemas import BrandVoiceProfile, CaptionRequest, IncomingMessage, Product
from agents.content.agent import ContentAgent
from api import routes_meta


def test_razorpay_checkout_signature_uses_constant_time_comparable_hmac(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "payment-secret")
    raw = b"order_live|payment_live"
    signature = hmac.new(b"payment-secret", raw, hashlib.sha256).hexdigest()
    assert RazorpayGateway.verify_checkout_signature("order_live", "payment_live", signature)
    assert not RazorpayGateway.verify_checkout_signature("order_other", "payment_live", signature)


def test_razorpay_webhook_signature_validates_exact_raw_body(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "webhook-secret")
    body = b'{"event":"payment.captured"}'
    signature = hmac.new(b"webhook-secret", body, hashlib.sha256).hexdigest()
    assert RazorpayGateway.verify_webhook_signature(body, signature)
    assert not RazorpayGateway.verify_webhook_signature(body + b" ", signature)


def test_razorpay_payment_link_request_is_tied_to_internal_order(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp-test")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "secret")
    calls = []
    class Response:
        def raise_for_status(self): pass
        def json(self): return {"id": "plink_1", "short_url": "https://rzp.io/pay/1", "amount": 1200}
    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response()
    monkeypatch.setattr("core.payments.httpx.post", post)
    result = RazorpayGateway().create_payment_link(internal_order_id="SP-ORDER-1", amount_paise=1200,
        description="1 x Product", customer_phone="9876543210")
    assert result["short_url"].startswith("https://")
    assert calls[0][0].endswith("/payment_links")
    assert calls[0][1]["json"]["reference_id"] == "SP-ORDER-1"
    assert calls[0][1]["json"]["amount"] == 1200


def test_razorpay_create_order_sends_minor_units_and_server_credentials(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "test-secret")
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"id": "order_test", "amount": 290000, "currency": "INR"}

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response()

    monkeypatch.setattr("core.payments.httpx.post", post)
    result = RazorpayGateway().create_order(internal_order_id="SP-260101-ABC123", amount_paise=290000)
    assert result["id"] == "order_test"
    assert calls[0][0] == "https://api.razorpay.com/v1/orders"
    assert calls[0][1]["auth"] == ("rzp_test_key", "test-secret")
    assert calls[0][1]["json"]["amount"] == 290000
    assert calls[0][1]["json"]["currency"] == "INR"


def test_meta_webhook_signature_and_message_normalization(monkeypatch):
    secret = "meta-secret"
    monkeypatch.setattr(settings, "META_APP_SECRET", secret)
    body = b"payload"
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    client = MetaCloudAPI()
    assert client.verify_signature(body, signature)
    assert not client.verify_signature(body + b"!", signature)

    messages = client.incoming_messages({"entry": [{"changes": [{"value": {"messages": [
        {"id": "wamid.1", "from": "919000000000", "text": {"body": "Is the moonstone ring in stock?"}},
    ]}}], "messaging": [{"sender": {"id": "ig-user"}, "message": {"mid": "ig.1", "text": "Hello"}}]}]})
    assert [(message.channel, message.message_id) for message in messages] == [
        ("whatsapp", "wamid.1"), ("instagram", "ig.1"),
    ]


def test_meta_whatsapp_send_uses_phone_number_messages_endpoint(monkeypatch):
    monkeypatch.setattr(settings, "META_ACCESS_TOKEN", "meta-test-token")
    monkeypatch.setattr(settings, "META_WHATSAPP_PHONE_NUMBER_ID", "phone-123")
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"messages": [{"id": "wamid.reply"}]}

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response()

    monkeypatch.setattr("core.meta.httpx.post", post)
    response = MetaCloudAPI().send_text("whatsapp", "customer-1", "Your order is ready.")
    assert response["messages"][0]["id"] == "wamid.reply"
    assert calls[0][0].endswith("/phone-123/messages")
    assert calls[0][1]["headers"]["Authorization"] == "Bearer meta-test-token"
    assert calls[0][1]["json"]["to"] == "customer-1"
    assert calls[0][1]["json"]["text"]["body"] == "Your order is ready."


def test_shiprocket_authentication_and_adhoc_order_contract(monkeypatch):
    monkeypatch.setattr(settings, "SHIPROCKET_EMAIL", "api@example.test")
    monkeypatch.setattr(settings, "SHIPROCKET_PASSWORD", "test-password")
    monkeypatch.setattr(settings, "SHIPROCKET_PICKUP_LOCATION", "Warehouse")
    calls = []

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/auth/login"):
            return Response({"token": "shiprocket-test-token"})
        return Response({"shipment_id": 12345, "order_id": 67890})

    monkeypatch.setattr("core.shipping.httpx.post", post)
    client = ShiprocketClient()
    result = client.create_order(
        order_id="SP-260101-ABC123", customer_name="Asha Rao", phone="9876543210",
        email="asha@example.test", address="10 Garden Lane", city="Jaipur", state="Rajasthan",
        postal_code="302001", product_name="Ceramic Planter", quantity=2,
        unit_price=1200, length_cm=10, breadth_cm=10, height_cm=12, weight_kg=0.8,
    )
    assert result["shipment_id"] == 12345
    assert calls[0][0].endswith("/auth/login")
    assert calls[0][1]["json"] == {"email": "api@example.test", "password": "test-password"}
    assert calls[1][0].endswith("/orders/create/adhoc")
    assert calls[1][1]["headers"]["Authorization"] == "Bearer shiprocket-test-token"
    assert calls[1][1]["json"]["order_items"][0]["name"] == "Ceramic Planter"


@pytest.mark.asyncio
async def test_meta_webhook_acknowledges_after_persisting_outbox(monkeypatch):
    body = b"{}"
    scope = {
        "type": "http", "method": "POST", "path": "/webhooks/meta",
        "headers": [], "query_string": b"", "scheme": "https",
        "server": ("sellerpilot.test", 443), "client": ("meta", 443),
        "http_version": "1.1",
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(scope, receive)
    message = IncomingMessage(
        message_id="wamid.duplicate", customer_id="customer", channel="whatsapp", text="Hi",
    )
    class FakeDB:
        def __init__(self): self.rows = []
        def add(self, row): self.rows.append(row)
        def commit(self): pass
        def rollback(self): pass

    db = FakeDB()
    sent = []
    monkeypatch.setattr(routes_meta.meta_cloud, "verify_signature", lambda *_: True)
    monkeypatch.setattr(routes_meta.meta_cloud, "incoming_messages", lambda _: [message])
    monkeypatch.setattr(routes_meta.meta_cloud, "send_text", lambda *args: sent.append(args))
    result = await routes_meta.receive_meta_webhook(request, "sha256=verified", db)
    assert result == {"received": 1, "queued": 1, "statuses_updated": 0}
    assert db.rows[0].event_type == "meta_message"
    assert sent == []


def test_production_llm_never_returns_deterministic_caption_without_live_client(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    agent = ContentAgent(
        brand_voice_profile=BrandVoiceProfile(tone_descriptors=[], emoji_style="minimal"),
        llm_client=ClaudeClient(api_key=""),
    )
    product = Product(id="p-1", name="Silver Ring", price=100, category="Rings",
                      material="Silver", description="Handmade ring")
    with pytest.raises(LLMUnavailableError):
        agent.generate_caption(CaptionRequest(product=product))


def test_llm_connection_endpoint_returns_a_clear_service_unavailable_without_credentials(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "USE_MOCKS", False)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(claude_client, "_client", None)
    with pytest.raises(HTTPException) as error:
        check_llm(None)
    assert error.value.status_code == 503
    assert "API key is not configured" in error.value.detail


def test_gemini_schema_strips_keys_the_provider_rejects():
    """Gemini's response_schema rejects plain JSON Schema keys such as "title".

    Pydantic emits "title" on every model and field, which made every structured
    Gemini call fail with "ValueError: Unknown field for Schema: title" - the content
    and commerce agents could never produce a draft on a Gemini-only deployment.
    """
    from core.llm import to_gemini_schema
    from core.schemas import CaptionResult, CommerceDecision

    for model in (CaptionResult, CommerceDecision):
        raw = model.model_json_schema()
        assert "title" in json.dumps(raw), f"{model.__name__} schema changed; test is stale"

        converted = json.dumps(to_gemini_schema(raw))
        for rejected in ('"title"', '"default"', '"anyOf"', '"$defs"', '"$ref"'):
            assert rejected not in converted, f"{rejected} survived for {model.__name__}"

    # The contract itself must survive the narrowing.
    caption = to_gemini_schema(CaptionResult.model_json_schema())
    assert caption["type"] == "object"
    assert "caption" in caption["properties"]
    assert set(CaptionResult.model_json_schema()["required"]) == set(caption["required"])


def test_gemini_schema_collapses_optional_into_nullable():
    """Optional[X] becomes an anyOf with a null branch, which Gemini does not accept."""
    from core.llm import to_gemini_schema

    converted = to_gemini_schema({
        "type": "object",
        "title": "Example",
        "properties": {
            "note": {"anyOf": [{"type": "string"}, {"type": "null"}], "description": "Optional note"},
            "tags": {"type": "array", "items": {"type": "string", "title": "Tag"}},
        },
        "required": ["tags"],
    })
    assert converted["properties"]["note"] == {
        "type": "string", "nullable": True, "description": "Optional note",
    }
    assert converted["properties"]["tags"]["items"] == {"type": "string"}
    assert "title" not in converted


def test_gemini_schema_resolves_nested_model_references():
    """$ref/$defs must be inlined; Gemini has no notion of schema references."""
    from core.llm import to_gemini_schema

    converted = to_gemini_schema({
        "type": "object",
        "$defs": {"Inner": {"type": "object", "title": "Inner", "properties": {"x": {"type": "integer"}}}},
        "properties": {"inner": {"$ref": "#/$defs/Inner"}},
    })
    assert converted["properties"]["inner"] == {"type": "object", "properties": {"x": {"type": "integer"}}}


def test_gemini_structured_call_sends_schema_system_prompt_and_image(tmp_path, monkeypatch):
    """Pin the google-genai request shape the agents depend on.

    GeminiClient is the only live provider on a Gemini-keyed deployment, so a dropped
    system prompt or product image would silently change every generated reply, and a
    renamed usage field would silently zero out cost tracking.
    """
    from types import SimpleNamespace

    from core.llm import GeminiClient
    from core.schemas import CaptionResult

    image = tmp_path / "product.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    captured: dict[str, object] = {}

    class FakeResponse:
        text = json.dumps({"caption": "A warm caption.", "hashtags": ["#x"],
                           "voice_match_notes": "Matches the brand voice."})
        usage_metadata = SimpleNamespace(prompt_token_count=11, candidates_token_count=7)

    class FakeModels:
        def generate_content(self, **kwargs):
            captured.update(kwargs)
            return FakeResponse()

    client = GeminiClient(api_key="")
    client._client = SimpleNamespace(models=FakeModels())
    recorded: list[tuple] = []
    monkeypatch.setattr(client, "_record_call", lambda *args, **kwargs: recorded.append(args))

    result = client.generate_structured_output(
        prompt="Describe the product.", response_model=CaptionResult,
        system_prompt="Stay factual.", image_path=str(image),
    )

    assert result.caption == "A warm caption."
    config = captured["config"]
    assert config.system_instruction == "Stay factual."
    assert config.response_mime_type == "application/json"
    assert "caption" in config.response_schema["properties"]
    assert "title" not in json.dumps(config.response_schema)
    parts = captured["contents"][0].parts
    assert parts[0].inline_data.mime_type == "image/png"
    assert parts[-1].text == "Describe the product."
    # google-genai renamed candidate_token_count to candidates_token_count.
    assert recorded[0][2:5] == (11, 7, "success")
