"""FastAPI entry point for the SellerPilot storefront and seller operations API."""

from contextlib import asynccontextmanager, suppress
import asyncio
import logging
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import AsyncGenerator

from fastapi import FastAPI, HTTPException, Request
from fastapi import Depends
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from slowapi.errors import RateLimitExceeded

from agents.content.agent import ContentAgent
from agents.inventory.service import SQLiteInventoryService
from api.routes_chat import router as chat_router
from api.routes_content import router as content_router
from api.routes_inventory import router as inventory_router
from api.routes_orders import router as orders_router, webhook_router as payment_webhook_router
from api.routes_meta import router as meta_webhook_router
from api.routes_telegram import router as telegram_router
from api.routes_billing import router as billing_router, webhook_router as billing_webhook_router
from api.routes_shopify import router as shopify_router, webhook_router as shopify_webhook_router
from api.routes_woocommerce import router as woocommerce_router, webhook_router as woocommerce_webhook_router
from api.routes_admin import router as admin_router
from api.meta_worker import outbox_worker
from api.telegram_worker import telegram_polling_worker
from api.agent_scheduler import agent_scheduler
from api.webhook_worker import webhook_worker_loop
from api.routes_auth import router as auth_router
from api.routes_tenants import router as tenant_router
from api.routes_privacy import router as privacy_router
from api.routes_analytics import router as analytics_router
from api.routes_payouts import router as payouts_router
from api.middleware import RequestSecurityMiddleware, TenantContextMiddleware
from api.routes_orders import order_expiry_scheduler
from core.rate_limit import limiter
from core.config import settings
from core.llm import LLMUnavailableError, get_llm_client
from core.mocks import MockInventoryService
from core.security import require_seller_access
from core.logging_redactor import PiiRedactingJsonFormatter, redact_pii
from core.metrics import metrics_collector
from db.base import engine, init_db, SessionLocal
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id
from db.agent_models import CaptionDraftORM, LLMCallORM, SellerNotificationORM, WebhookOutboxORM  # noqa: F401
from db.tenant_models import MembershipORM, UserORM  # noqa: F401
from orchestrator.graph import SellerPilotOrchestrator
from core.meta import meta_cloud
from core.payments import razorpay_gateway
from core.shipping import shiprocket
from core.tenants import tenant_setting
from sqlalchemy import text

_handler = logging.StreamHandler()
_handler.setFormatter(PiiRedactingJsonFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
_request_id: ContextVar[str] = ContextVar("request_id", default="")
_factory = logging.getLogRecordFactory()
def _record_factory(*args, **kwargs):
    record = _factory(*args, **kwargs)
    record.request_id = _request_id.get()
    return record
logging.setLogRecordFactory(_record_factory)
_request_counts: dict[tuple[str, int], int] = {}
_request_elapsed = 0.0


class RequestMetricsMiddleware:
    def __init__(self, app): self.app = app
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raw = dict(scope.get("headers", [])).get(b"x-request-id", b"").decode("ascii", "ignore")
        rid = raw if len(raw) <= 64 and raw.replace("-", "").isalnum() else uuid.uuid4().hex
        token = _request_id.set(rid)
        started = time.perf_counter()
        status = 500
        async def wrapped(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"].append((b"x-request-id", rid.encode("ascii")))
            await send(message)
        try:
            await self.app(scope, receive, wrapped)
        finally:
            elapsed = time.perf_counter() - started
            global _request_elapsed
            _request_elapsed += elapsed
            if scope.get("path") != "/metrics":
                method = scope.get("method", "GET")
                key = (method, status)
                _request_counts[key] = _request_counts.get(key, 0) + 1
                metrics_collector.observe_http_request(method, status, elapsed)
            _request_id.reset(token)


logger = logging.getLogger("sellerpilot.api")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    settings.validate_production()
    if settings.SENTRY_DSN:
        import sentry_sdk
        def _sentry_before_send(event, hint):
            return redact_pii(event)
        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            environment=settings.APP_ENV,
            traces_sample_rate=0.05,
            send_default_pii=False,
            before_send=_sentry_before_send,
        )
    if settings.APP_ENV == "production" and engine.dialect.name != "postgresql":
        raise RuntimeError("Production deployments require PostgreSQL.")
    if settings.APP_ENV == "production" and (not settings.PII_ENCRYPTION_KEY or not settings.TENANT_ENCRYPTION_KEY):
        raise RuntimeError("Production requires PII_ENCRYPTION_KEY and TENANT_ENCRYPTION_KEY.")
    init_db()

    inventory = MockInventoryService() if settings.USE_MOCKS else SQLiteInventoryService()
    content = ContentAgent()
    app.state.orchestrator = SellerPilotOrchestrator(inventory=inventory, content=content)
    app.state.inventory_service = inventory
    app.state.content_service = content
    tasks = []
    if settings.RUN_BACKGROUND_WORKERS:
        tasks = [
            asyncio.create_task(order_expiry_scheduler()),
            asyncio.create_task(outbox_worker(app)),
            asyncio.create_task(agent_scheduler(app)),
            asyncio.create_task(webhook_worker_loop(app)),
        ]
        # Telegram long polling is the development transport: opt-in, because Telegram
        # refuses getUpdates while a webhook is registered for the same bot.
        if settings.TELEGRAM_POLLING_ENABLED:
            tasks.append(asyncio.create_task(telegram_polling_worker(app)))
    logger.info("SellerPilot started (mocks=%s, Claude configured=%s, model=%s).",
                settings.USE_MOCKS, bool(settings.ANTHROPIC_API_KEY), settings.ANTHROPIC_MODEL)
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="SellerPilot AI",
    description="Category-agnostic D2C commerce operations, customer care and content API.",
    version="2.0.0",
    lifespan=lifespan,
    docs_url=None if settings.APP_ENV == "production" else "/docs",
    redoc_url=None if settings.APP_ENV == "production" else "/redoc",
    openapi_url=None if settings.APP_ENV == "production" else "/openapi.json",
)
app.state.limiter = limiter
@app.exception_handler(RateLimitExceeded)
async def safe_rate_limit_error(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    message = "You have sent too many requests. Please wait and try again."
    return JSONResponse(status_code=429, content={"error": {"code": "rate_limited", "message": message}, "detail": message})


@app.exception_handler(StarletteHTTPException)
async def safe_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail: str | dict[str, object]
    if exc.status_code == 503 and isinstance(exc.detail, str) and exc.detail:
        # 503s are raised by this codebase with copy meant for the reader -
        # "Product image storage is not configured", and the like. Hiding them
        # behind a generic apology leaves people guessing at a setting they
        # could have fixed in a minute. Other 5xx stay opaque: those carry
        # exception text that may describe internals.
        message, detail = exc.detail, exc.detail
    elif exc.status_code >= 500:
        message, detail = "The service could not complete the request.", "The service could not complete the request."
    elif isinstance(exc.detail, str):
        message, detail = exc.detail, exc.detail
    elif isinstance(exc.detail, dict):
        message = str(exc.detail.get("message", "The request could not be completed."))
        detail = exc.detail
    else:
        message, detail = "The request could not be completed.", "The request could not be completed."
    return JSONResponse(status_code=exc.status_code, headers=exc.headers,
                        content={"error": {"code": "http_error", "message": message}, "detail": detail})


@app.exception_handler(RequestValidationError)
async def safe_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    message = "Invalid request. Check the supplied fields and try again."
    return JSONResponse(status_code=422, content={"error": {"code": "validation_error", "message": message}, "detail": message})


@app.exception_handler(Exception)
async def safe_internal_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error("Unhandled request failure method=%s path=%s", request.method, request.url.path)
    message = "An unexpected error occurred. Please try again."
    return JSONResponse(status_code=500, content={"error": {"code": "internal_error", "message": message}, "detail": message})


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Webhook-Secret", "X-Tenant-ID", "X-CSRF-Token"],
)
app.add_middleware(RequestSecurityMiddleware)
app.add_middleware(TenantContextMiddleware)
app.add_middleware(RequestMetricsMiddleware)


@app.get("/metrics", include_in_schema=False)
def metrics(request: Request) -> PlainTextResponse:
    supplied = request.headers.get("authorization", "")
    expected = f"Bearer {settings.METRICS_TOKEN}" if settings.METRICS_TOKEN else ""
    import secrets
    if not expected or not secrets.compare_digest(supplied, expected):
        raise HTTPException(status_code=404, detail="Not found")
    metrics_text = metrics_collector.generate_prometheus_metrics()
    return PlainTextResponse(metrics_text, media_type="text/plain; version=0.0.4")

app.include_router(chat_router)
app.include_router(auth_router)
app.include_router(tenant_router)
app.include_router(privacy_router)
app.include_router(analytics_router)
app.include_router(payouts_router)
app.include_router(orders_router)
app.include_router(payment_webhook_router)
app.include_router(meta_webhook_router)
app.include_router(inventory_router)
app.include_router(content_router)
app.include_router(telegram_router)
app.include_router(billing_router)
app.include_router(billing_webhook_router)
app.include_router(shopify_router)
app.include_router(shopify_webhook_router)
app.include_router(woocommerce_router)
app.include_router(woocommerce_webhook_router)
app.include_router(admin_router)


@app.get("/health", tags=["system"])
def health_check() -> dict:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        database_ok = True
    except Exception:
        database_ok = False
    return {
        "status": "healthy" if database_ok else "unhealthy",
        "app": "SellerPilot AI",
        "store_name": tenant_setting("STORE_NAME") or "Your brand",
        "store_currency": tenant_setting("STORE_CURRENCY"),
        "store_locale": tenant_setting("STORE_LOCALE"),
        "environment": settings.APP_ENV,
        "mocks_enabled": settings.USE_MOCKS,
        "database": "sqlite" if settings.DATABASE_URL.startswith("sqlite") else "configured",
        "database_backend": engine.dialect.name,
        "production_database_supported": settings.APP_ENV != "production" or engine.dialect.name == "postgresql",
        "database_healthy": database_ok,
        # Report the provider the agents actually resolve to. Checking only the
        # Anthropic key made a working Gemini-only deployment look unconfigured.
        "llm_configured": bool(settings.ANTHROPIC_API_KEY or settings.GEMINI_API_KEY),
        "llm_provider": "anthropic" if settings.ANTHROPIC_API_KEY else ("gemini" if settings.GEMINI_API_KEY else "none"),
        "llm_model": settings.ANTHROPIC_MODEL if settings.ANTHROPIC_API_KEY else settings.GEMINI_MODEL,
        "anthropic_configured": bool(settings.ANTHROPIC_API_KEY),
        "gemini_configured": bool(settings.GEMINI_API_KEY),
        "integrations": {
            "meta_webhooks": meta_cloud.webhook_configured,
            "meta_access": bool(tenant_setting("META_ACCESS_TOKEN")),
            "meta_whatsapp": bool(tenant_setting("META_ACCESS_TOKEN") and tenant_setting("META_WHATSAPP_PHONE_NUMBER_ID")),
            "meta_instagram": bool(tenant_setting("META_ACCESS_TOKEN") and tenant_setting("META_INSTAGRAM_PAGE_ID")),
            "telegram": bool(tenant_setting("TELEGRAM_BOT_TOKEN")),
            "razorpay": razorpay_gateway.configured and bool(tenant_setting("RAZORPAY_WEBHOOK_SECRET")),
            "shiprocket": shiprocket.configured,
        },
    }


@app.get("/health/ready", tags=["system"])
def readiness_check() -> dict:
    """Deployment readiness reports configured live dependencies without exposing secrets."""
    with SessionLocal() as db:
        active_tenant = db.query(TenantORM).filter_by(id=current_tenant_id.get()).first()
        from db.inventory_models import ProductORM
        catalog_count = db.query(ProductORM).filter(ProductORM.is_active.is_(True)).count()
    checks = {
        "database": health_check()["database_healthy"],
        "postgresql": settings.APP_ENV != "production" or engine.dialect.name == "postgresql",
        "tenant_encryption": bool(settings.TENANT_ENCRYPTION_KEY),
        "pii_encryption": bool(settings.PII_ENCRYPTION_KEY),
        "live_llm": bool(settings.ANTHROPIC_API_KEY),
        "seller_auth": bool((active_tenant and active_tenant.api_key_hash) or
                             (current_tenant_id.get() == "default" and settings.SELLER_API_TOKEN)),
        "meta": meta_cloud.webhook_configured and bool(
            tenant_setting("META_ACCESS_TOKEN") and tenant_setting("META_WHATSAPP_PHONE_NUMBER_ID") and tenant_setting("META_INSTAGRAM_PAGE_ID")
        ),
        "razorpay": razorpay_gateway.configured and bool(tenant_setting("RAZORPAY_WEBHOOK_SECRET")),
        "shiprocket": shiprocket.configured,
        "object_storage": bool(settings.S3_BUCKET),
        "metrics_auth": bool(settings.METRICS_TOKEN),
        "mock_services_disabled": not settings.USE_MOCKS,
    }
    warnings = {}
    if catalog_count == 0:
        warnings["catalog_empty"] = True
    ready = all(checks.values()) if settings.APP_ENV == "production" else checks["database"]
    result = {"ready": ready, "environment": settings.APP_ENV, "checks": checks, "warnings": warnings}
    if not ready:
        raise HTTPException(status_code=503, detail=result)
    return result


@app.post("/llm/check", tags=["system"])
def check_llm(_seller: None = Depends(require_seller_access)) -> dict:
    """Explicit live connectivity check against the active provider; never at startup.

    Reports the provider the agents actually use, so a Gemini-only deployment is not
    told its model is unconfigured.
    """
    client = get_llm_client()
    try:
        result = client.check_connection()
    except LLMUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"provider": type(client).__name__.replace("Client", "").lower(), **result}


@app.get("/llm/status", tags=["system"])
def llm_status(_seller: None = Depends(require_seller_access)) -> dict:
    client = get_llm_client()
    return {"provider": type(client).__name__.replace("Client", "").lower(),
            "configured": bool(client.api_key), "model": client.model,
            "client_ready": client.client_ready,
            "last_error": client.last_error,
            "anthropic_configured": bool(settings.ANTHROPIC_API_KEY),
            "gemini_configured": bool(settings.GEMINI_API_KEY)}


# Deployed environments keep normal caching; only a developer's own machine
# serves the workspace uncached. Staging is a real deployment over the network,
# often on a free plan that sleeps, so re-fetching every asset on every page
# load there would cost latency to solve a problem nobody has on a remote host.
CACHING_ENVIRONMENTS = ("production", "staging")


class DevNoCacheStaticFiles(StaticFiles):
    """Serve the workspace without browser caching while developing.

    A cached stylesheet makes an edit look like it never happened: the browser
    keeps the old file and the workspace renders as it did before. Deployed
    environments keep normal caching, where versioned asset links handle the
    invalidation.
    """

    def is_not_modified(self, response_headers, request_headers) -> bool:
        if settings.APP_ENV not in CACHING_ENVIRONMENTS:
            return False
        return super().is_not_modified(response_headers, request_headers)

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        if settings.APP_ENV not in CACHING_ENVIRONMENTS:
            response.headers["Cache-Control"] = "no-store, must-revalidate"
        return response


web_dir = Path(__file__).resolve().parent.parent / "web"
if web_dir.exists():
    app.mount("/", DevNoCacheStaticFiles(directory=web_dir, html=True), name="storefront")
