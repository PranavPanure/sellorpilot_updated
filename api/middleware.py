"""Request body limits and baseline browser security headers."""

import json
import logging
from urllib.parse import parse_qs
from typing import Any

from core.config import settings
from core.tenants import current_tenant_settings, decrypt_tenant_settings
from db.tenant_scope import current_tenant_id

logger = logging.getLogger(__name__)


# Razorpay's hosted payment button is loaded from their CDN and its script calls
# eval(). 'unsafe-eval' cannot be scoped to one origin - granting it re-enables
# eval() and new Function() for *every* script on the page - so it is confined to
# the standalone payment page, which renders nothing a customer supplied. The
# workspace, which does render customer chat, keeps the strict policy.
# Both spellings are needed: a CSP wildcard matches subdomains only, so
# "*.razorpay.com" does not cover the apex, which checkout actually frames.
RAZORPAY_ORIGIN = "https://razorpay.com https://*.razorpay.com"
PAYMENT_PAGE_PATHS = frozenset({"/pay", "/pay/", "/pay.html"})

_CSP_SHARED = (
    "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
    "img-src 'self' data: https:; font-src 'self' data: https://fonts.gstatic.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
)

CSP_STRICT = (
    _CSP_SHARED + "form-action 'self'; connect-src 'self'; script-src 'self'"
).encode()

CSP_PAYMENT_PAGE = (
    _CSP_SHARED
    + f"form-action 'self' {RAZORPAY_ORIGIN}; connect-src 'self' {RAZORPAY_ORIGIN}; "
    + f"frame-src {RAZORPAY_ORIGIN}; child-src {RAZORPAY_ORIGIN}; "
    + f"script-src 'self' 'unsafe-eval' {RAZORPAY_ORIGIN}"
).encode()


def csp_for_path(path: str) -> bytes:
    """The payment page needs Razorpay and eval; nothing else does."""
    return CSP_PAYMENT_PAGE if path in PAYMENT_PAGE_PATHS else CSP_STRICT


class RequestSecurityMiddleware:
    """Bound request memory use and add security headers to every HTTP response."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.max_body_bytes = settings.MAX_REQUEST_BODY_BYTES

    @staticmethod
    async def _send_too_large(send) -> None:
        body = b'{"error":{"code":"request_too_large","message":"Request body exceeds the allowed size."},"detail":"Request body exceeds the allowed size."}'
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"strict-origin-when-cross-origin"),
            (b"content-security-policy", b"default-src 'self'; base-uri 'self'; frame-ancestors 'none'; object-src 'none'"),
        ]
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = next((value for key, value in scope.get("headers", []) if key.lower() == b"content-length"), None)
        if content_length:
            try:
                if int(content_length) > self.max_body_bytes:
                    await self._send_too_large(send)
                    return
            except ValueError:
                logger.debug("Ignoring malformed Content-Length header; body size enforced by streaming.")

        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self.max_body_bytes:
                await self._send_too_large(send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break

        body = b"".join(chunks)
        state = scope.setdefault("state", {})
        if scope.get("method") in {"POST", "PUT", "PATCH"}:
            try:
                payload = json.loads(body) if body else {}
                if isinstance(payload, dict):
                    subject = payload.get("customer_id")
                    if isinstance(subject, str) and subject:
                        state["rate_session_id"] = subject[:128]
            except (ValueError, UnicodeDecodeError) as exc:
                logger.debug("Could not derive rate-limit session id from body: %s", type(exc).__name__)

        body_sent = False

        async def replay_receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def secure_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {key.lower() for key, _ in headers}
                security_headers = {
                    b"x-content-type-options": b"nosniff",
                    b"referrer-policy": b"strict-origin-when-cross-origin",
                    b"content-security-policy": csp_for_path(scope.get("path", "")),
                }
                for key, value in security_headers.items():
                    if key not in existing:
                        headers.append((key, value))
                message["headers"] = headers
            await send(message)

        await self.app(scope, replay_receive, secure_send)


class TenantContextMiddleware:
    """Bind ORM query/write filters to the tenant selected for one request."""
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        query = parse_qs(scope.get("query_string", b"").decode("ascii", errors="ignore"))
        path = scope.get("path", "")
        webhook_tenant = None
        if path == "/webhooks/razorpay":
            webhook_tenant = query.get("tenant_id", [None])[0]
        elif path.startswith("/webhooks/telegram/"):
            parts = path.removeprefix("/webhooks/telegram/").split("/")
            if parts and parts[0]:
                webhook_tenant = parts[0]
        elif path.startswith("/webhooks/shopify/"):
            parts = path.removeprefix("/webhooks/shopify/").split("/")
            if parts and parts[0]:
                webhook_tenant = parts[0]
        raw_id = headers.get(b"x-tenant-id", webhook_tenant.encode() if webhook_tenant else settings.TENANT_ID.encode()).decode("ascii", errors="ignore")
        if len(raw_id) > 64 or not raw_id.replace("-", "").replace("_", "").isalnum():
            body = b'{"error":{"code":"invalid_tenant","message":"Invalid tenant identifier."}}'
            await send({"type": "http.response.start", "status": 400,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        token = current_tenant_id.set(raw_id)
        settings_token = current_tenant_settings.set({})
        try:
            # Encrypted per-merchant provider and storefront settings are loaded
            # only for this request context; platform secrets remain in env.
            from db.base import SessionLocal
            from db.tenant_models import TenantORM
            with SessionLocal() as db:
                tenant = db.query(TenantORM).filter_by(id=raw_id).first()
                if tenant and tenant.encrypted_settings:
                    try:
                        current_tenant_settings.set(decrypt_tenant_settings(tenant.encrypted_settings))
                    except Exception:
                        current_tenant_settings.set({})
            await self.app(scope, receive, send)
        finally:
            current_tenant_settings.reset(settings_token)
            current_tenant_id.reset(token)
