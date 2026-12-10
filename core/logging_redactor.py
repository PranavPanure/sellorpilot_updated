"""Structured JSON logging with comprehensive PII redaction and request ID propagation."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from db.tenant_scope import current_tenant_id

# Regex patterns for identifying sensitive Personally Identifiable Information (PII)
EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b")
PHONE_PATTERN = re.compile(r"(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}\b|\b(?:\+?91|0)?[6-9]\d{9}\b")
CARD_PATTERN = re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b|\b\d{15,16}\b")
SECRET_TOKEN_PATTERN = re.compile(
    r"(?i)\b(shpat_[a-fA-F0-9]{32}|shpss_[a-fA-F0-9]{32}|sk-ant-[a-zA-Z0-9_\-]{30,}|[0-9]{9,10}:[a-zA-Z0-9_\-]{35})\b"
)
BEARER_AUTH_PATTERN = re.compile(r"(?i)\bBearer\s+[a-zA-Z0-9_\-\.]{12,}\b")
# Telegram bot tokens are <bot_id>:<secret>. Two shapes leak in practice and neither is
# caught by SECRET_TOKEN_PATTERN above: bot ids outside 9-10 digits, and the token inside
# an api.telegram.org URL, where the preceding "bot" defeats a word-boundary anchor
# (httpx errors carry the full request URL). PHONE_PATTERN would otherwise mask only the
# 10-digit bot id and leave the secret half in the clear, so these run first.
TELEGRAM_BOT_URL_PATTERN = re.compile(r"(?i)/bot\d{8,12}:[A-Za-z0-9_-]{35,}")
TELEGRAM_TOKEN_PATTERN = re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{35,}")
KEY_VALUE_SECRET_PATTERN = re.compile(
    r'(?i)(["\']?(?:api[_-]?key|secret|password|access[_-]?token|auth[_-]?token|token|card_number|cvv|pin)["\']?\s*[:=]\s*["\']?)([^"\'\s,}{]+)(["\']?)'
)

SENSITIVE_KEY_NAMES = {
    "password", "secret", "token", "api_key", "access_token", "customer_phone",
    "customer_email", "phone", "email", "card_number", "cvv", "pin", "auth_token",
    "authorization", "x-webhook-secret", "webhook_secret", "encryption_key"
}


def redact_pii_string(text: str) -> str:
    """Redact sensitive PII from a single string value."""
    if not isinstance(text, str) or not text:
        return text

    # First redact known token formats. Telegram URL form before the bare-token form, so
    # the "/bot" prefix survives and the message stays readable as a URL.
    text = TELEGRAM_BOT_URL_PATTERN.sub("/bot[REDACTED_TOKEN]", text)
    text = TELEGRAM_TOKEN_PATTERN.sub("[REDACTED_TOKEN]", text)
    text = SECRET_TOKEN_PATTERN.sub("[REDACTED_TOKEN]", text)
    text = BEARER_AUTH_PATTERN.sub("Bearer [REDACTED_TOKEN]", text)

    # Redact key-value secrets in structured/query strings
    text = KEY_VALUE_SECRET_PATTERN.sub(r"\1[REDACTED_SECRET]\3", text)

    # Redact card numbers
    text = CARD_PATTERN.sub("[REDACTED_CARD]", text)

    # Redact email addresses
    text = EMAIL_PATTERN.sub("[REDACTED_EMAIL]", text)

    # Redact phone numbers
    text = PHONE_PATTERN.sub("[REDACTED_PHONE]", text)

    return text


def redact_pii(data: Any) -> Any:
    """Recursively redact sensitive PII across arbitrary data structures (dict, list, str)."""
    if isinstance(data, str):
        return redact_pii_string(data)
    elif isinstance(data, dict):
        redacted = {}
        for k, v in data.items():
            key_str = str(k).lower().strip()
            if any(s in key_str for s in SENSITIVE_KEY_NAMES):
                redacted[k] = "[REDACTED]"
            else:
                redacted[k] = redact_pii(v)
        return redacted
    elif isinstance(data, list):
        return [redact_pii(item) for item in data]
    elif isinstance(data, tuple):
        return tuple(redact_pii(item) for item in data)
    return data


class PiiRedactingJsonFormatter(logging.Formatter):
    """Formatter that emits single-line structured JSON with PII redaction and request/tenant IDs."""

    def format(self, record: logging.LogRecord) -> str:
        # Get UTC ISO-8601 timestamp with milliseconds
        now = datetime.now(timezone.utc)
        iso_timestamp = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

        raw_message = record.getMessage()
        safe_message = redact_pii_string(raw_message)

        payload: dict[str, Any] = {
            "timestamp": iso_timestamp,
            "level": record.levelname,
            "logger": record.name,
            "message": safe_message,
        }

        # Request ID propagation
        request_id = getattr(record, "request_id", "")
        if not request_id:
            # Check contextvar if not directly on record
            from api.main import _request_id
            request_id = _request_id.get()
        if request_id:
            payload["request_id"] = str(request_id)

        # Tenant ID propagation
        try:
            tenant_id = current_tenant_id.get()
            if tenant_id and tenant_id != "*":
                payload["tenant_id"] = tenant_id
        except Exception:
            pass

        # Extra attributes attached to the LogRecord (excluding standard LogRecord fields)
        standard_attrs = {
            "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
            "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
            "created", "msecs", "relativeCreated", "thread", "threadName",
            "processName", "process", "request_id", "message"
        }
        extras = {k: redact_pii(v) for k, v in record.__dict__.items() if k not in standard_attrs and not k.startswith("_")}
        if extras:
            payload["extra"] = extras

        # Exception formatting
        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            payload["exception"] = redact_pii_string(exc_text)

        return json.dumps(payload, ensure_ascii=False)
