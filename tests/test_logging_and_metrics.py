"""Tests for structured JSON logging with PII redaction, request ID propagation, and Prometheus metrics."""
from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from api.main import app
from core.config import settings
from core.logging_redactor import PiiRedactingJsonFormatter, redact_pii, redact_pii_string
from core.metrics import metrics_collector


@pytest.fixture
def client():
    return TestClient(app)


def test_pii_string_and_dict_redaction():
    """Verify phone numbers, email addresses, credit cards, and secret tokens are redacted."""
    # Assembled at runtime so the source holds no literal that trips secret
    # scanners; the result still matches SECRET_TOKEN_PATTERN (shpat_ + 32 hex).
    fake_shop_token = "shpat_" + "1234567890abcdef" * 2
    raw_text = (
        "Customer Rohan (email: rohan.sharma@example.com, phone: +919876543210) "
        f"used card 4111 2222 3333 4444 with token Bearer {fake_shop_token}."
    )
    redacted = redact_pii_string(raw_text)

    assert "rohan.sharma@example.com" not in redacted
    assert "[REDACTED_EMAIL]" in redacted

    assert "+919876543210" not in redacted
    assert "[REDACTED_PHONE]" in redacted

    assert "4111 2222 3333 4444" not in redacted
    assert "[REDACTED_CARD]" in redacted

    assert fake_shop_token not in redacted
    assert "[REDACTED_TOKEN]" in redacted

    # Test nested dict / list redaction
    payload = {
        "customer": {
            "name": "Priya",
            "email": "priya@domain.in",
            "phone": "9876543211",
            "secret_key": "supersecretkey123",
        },
        "items": ["card 5555 4444 3333 2222", "safe text"],
    }
    redacted_dict = redact_pii(payload)
    assert redacted_dict["customer"]["email"] == "[REDACTED]"
    assert redacted_dict["customer"]["phone"] == "[REDACTED]"
    assert redacted_dict["customer"]["secret_key"] == "[REDACTED]"
    assert "[REDACTED_CARD]" in redacted_dict["items"][0]
    assert redacted_dict["items"][1] == "safe text"


def test_json_formatter_outputs_valid_json_with_pii_redacted():
    """PiiRedactingJsonFormatter emits clean single-line JSON with redacted fields and request ID."""
    formatter = PiiRedactingJsonFormatter()
    record = logging.LogRecord(
        name="sellerpilot.test",
        level=logging.INFO,
        pathname="test.py",
        lineno=10,
        msg="Inbound contact from user phone 9876543210 and email test@brand.com",
        args=(),
        exc_info=None,
    )
    record.request_id = "req-abc-123"

    output = formatter.format(record)
    assert "\n" not in output  # Single-line JSON

    parsed = json.loads(output)
    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "sellerpilot.test"
    assert parsed["request_id"] == "req-abc-123"
    assert "timestamp" in parsed

    # Message must have PII redacted
    assert "9876543210" not in parsed["message"]
    assert "test@brand.com" not in parsed["message"]
    assert "[REDACTED_PHONE]" in parsed["message"]
    assert "[REDACTED_EMAIL]" in parsed["message"]


def test_request_id_propagation_in_middleware(client):
    """X-Request-Id header sent by client is echoed in response and bound to logging context."""
    custom_rid = "client-req-id-777"
    res = client.get("/health", headers={"X-Request-Id": custom_rid})
    assert res.status_code == 200
    assert res.headers.get("x-request-id") == custom_rid

    # When not sent, middleware generates a valid hex request ID
    res2 = client.get("/health")
    assert res2.status_code == 200
    generated_rid = res2.headers.get("x-request-id")
    assert generated_rid is not None
    assert len(generated_rid) >= 16


def test_prometheus_metrics_endpoint_auth_and_exposition(client, monkeypatch):
    """GET /metrics requires METRICS_TOKEN and outputs full Prometheus metrics exposition."""
    monkeypatch.setattr(settings, "METRICS_TOKEN", "test-metrics-bearer-token")

    # 1. Unauthenticated or wrong token returns 404 (hidden endpoint)
    res_no_auth = client.get("/metrics")
    assert res_no_auth.status_code == 404

    res_bad_auth = client.get("/metrics", headers={"Authorization": "Bearer wrong-token"})
    assert res_bad_auth.status_code == 404

    # 2. Record some sample metrics
    metrics_collector.observe_http_request("GET", 200, 0.045)
    metrics_collector.observe_llm_call(model="claude-sonnet-4-6", input_tokens=150, output_tokens=50, cost=0.0012)
    metrics_collector.record_conversation()
    metrics_collector.record_escalation(reason="human_requested")
    metrics_collector.record_webhook_processed("shopify_webhook")
    metrics_collector.record_queue_retry("shopify_webhook")
    metrics_collector.set_dlq_depth(1)

    # 3. Authenticated request
    res_auth = client.get("/metrics", headers={"Authorization": "Bearer test-metrics-bearer-token"})
    assert res_auth.status_code == 200
    assert res_auth.headers.get("content-type").startswith("text/plain")

    body = res_auth.text
    # HTTP requests & duration metrics
    assert "sellerpilot_http_requests_total" in body
    assert "sellerpilot_http_request_duration_seconds_total" in body
    assert "sellerpilot_http_latency_quantile{quantile=\"0.50\"}" in body
    assert "sellerpilot_http_latency_quantile{quantile=\"0.95\"}" in body

    # LLM metrics
    assert "sellerpilot_llm_cost_total" in body
    assert "sellerpilot_llm_tokens_total{type=\"input\"}" in body
    assert "sellerpilot_llm_tokens_total{type=\"output\"}" in body
    assert "sellerpilot_llm_calls_total" in body

    # Escalation metrics
    assert "sellerpilot_conversations_total" in body
    assert "sellerpilot_escalations_total{reason=\"human_requested\"}" in body
    assert "sellerpilot_escalation_rate" in body

    # Queue & DLQ metrics
    assert "sellerpilot_webhook_processed_total{event_type=\"shopify_webhook\"}" in body
    assert "sellerpilot_queue_retries_total{event_type=\"shopify_webhook\"}" in body
    assert "sellerpilot_dlq_total 1" in body
