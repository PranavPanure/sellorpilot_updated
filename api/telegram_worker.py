"""Long-polling worker for the Telegram Bot API (development transport).

Telegram offers two mutually exclusive inbound transports:

- ``setWebhook``, used in production. It needs a publicly reachable HTTPS URL, so
  local development would otherwise require a tunnel such as ngrok. That path lives
  in :mod:`api.routes_telegram`.
- ``getUpdates`` long polling, implemented here. It makes an outbound call only, so
  it works on plain localhost with no tunnel and no inbound firewall rule.

Telegram refuses ``getUpdates`` with HTTP 409 while a webhook is registered, so only
one of the two may be active for a given bot at a time. It also returns 409 when a
second poller is already running against the same bot. This worker therefore stays off
unless ``TELEGRAM_POLLING_ENABLED`` is set, and when it does hit a 409 it reports
Telegram's own description alongside both remedies rather than retrying in a tight loop.

Both transports converge on :func:`api.routes_telegram.process_telegram_update`, which
owns deduplication, group-chat rejection, ``/start`` deep links, button callbacks and
orchestrator dispatch. Nothing about reply generation or persistence is duplicated here.

Delivery guarantees: the polling offset is held in memory, so a restart may re-fetch
updates Telegram has not yet expired. That is harmless because
``process_telegram_update`` deduplicates on ``telegram:<tenant_id>:<update_id>`` in the
webhook outbox, making redelivery idempotent.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from starlette.requests import Request

from api.routes_telegram import process_telegram_update
from core.channels import _redact_token
from core.config import settings
from core.tenants import activate_tenant, tenant_setting
from db.base import SessionLocal

logger = logging.getLogger(__name__)

# Telegram caps getUpdates at 100 per call; a modest batch keeps each iteration short.
_UPDATE_BATCH_LIMIT = 100

# Updates we know how to route. Anything else is left unconfirmed-but-skipped by offset.
_ALLOWED_UPDATES = ["message", "callback_query"]

# Backoff after a transport failure, so a misconfigured bot cannot spin the loop.
_ERROR_BACKOFF_SECONDS = 5
_CONFLICT_BACKOFF_SECONDS = 60


class TelegramPollingConflict(RuntimeError):
    """Telegram will not serve getUpdates because a webhook is registered."""


def resolve_poll_tenant_id() -> str:
    """Tenant the dev poller delivers into, defaulting to the single-tenant TENANT_ID."""
    return (settings.TELEGRAM_POLL_TENANT_ID or settings.TENANT_ID or "default").strip()


def _synthetic_request(app: Any, tenant_id: str) -> Request:
    """Build the minimal ASGI request that process_incoming_message expects.

    The orchestrator path reads ``request.url.path`` to decide whether an inbound
    message is trusted, and reaches the orchestrator through ``request.app.state``.
    Polling has no real HTTP request, so this mirrors api.meta_worker's approach and
    presents the same path the webhook would have used.
    """
    path = f"/webhooks/telegram/{tenant_id}"
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "server": ("sellerpilot", 443),
        "client": ("telegram-poller", 0),
        "app": app,
    })


def read_poll_token(tenant_id: str) -> str:
    """Resolve the bot token for the polling tenant through the normal settings path.

    Uses ``tenant_setting`` so a token stored encrypted per tenant wins, with the
    development-only ``TELEGRAM_BOT_TOKEN`` env fallback behind it. The token is never
    logged or returned in an error message.

    Returns an empty string rather than raising if the tenant cannot be activated. A
    tenant whose encrypted_settings were written under a different TENANT_ENCRYPTION_KEY
    raises InvalidToken here, and letting that escape kills the worker task in a way that
    surfaces as a failure of whatever the app does next - it broke app shutdown, and an
    unrelated auth test with it. Polling being unavailable must not take the app down.
    """
    try:
        with SessionLocal() as db:
            with activate_tenant(db, tenant_id):
                return str(tenant_setting("TELEGRAM_BOT_TOKEN") or "").strip()
    except InvalidToken:
        logger.error(
            "Cannot read the Telegram bot token: tenant %s has settings that will not "
            "decrypt with the configured TENANT_ENCRYPTION_KEY. Re-save that tenant's "
            "settings, or point TELEGRAM_POLL_TENANT_ID at a readable tenant.",
            tenant_id,
        )
        return ""
    except Exception:
        logger.exception("Cannot read the Telegram bot token for tenant %s.", tenant_id)
        return ""


def route_update(app: Any, tenant_id: str, update: dict[str, Any]) -> dict[str, Any]:
    """Route a single polled update through the shared webhook handler.

    Runs in a worker thread: the handler underneath is synchronous SQLAlchemy plus
    synchronous outbound HTTP.
    """
    with SessionLocal() as db:
        with activate_tenant(db, tenant_id):
            request = _synthetic_request(app, tenant_id)
            return process_telegram_update(update, tenant_id, db, request)


async def poll_once(
    client: httpx.AsyncClient,
    token: str,
    offset: int | None,
    app: Any,
    tenant_id: str,
) -> int | None:
    """Fetch one batch of updates, route each, and return the next offset.

    Returns the offset to use on the next call, or the offset passed in when nothing
    was consumed. Raises httpx errors to the caller, which applies the backoff.
    """
    params: dict[str, Any] = {
        "timeout": max(0, int(settings.TELEGRAM_POLL_TIMEOUT_SECONDS)),
        "limit": _UPDATE_BATCH_LIMIT,
        "allowed_updates": _ALLOWED_UPDATES,
    }
    if offset is not None:
        params["offset"] = offset

    response = await client.post(
        f"https://api.telegram.org/bot{token}/getUpdates",
        json=params,
        timeout=settings.TELEGRAM_POLL_TIMEOUT_SECONDS + 10,
    )

    if response.status_code == 409:
        # Telegram uses 409 for two distinct causes, and guessing the wrong one sends
        # you hunting a webhook that does not exist. Report its own description and
        # name both remedies.
        try:
            description = str(response.json().get("description", "")).strip()
        except Exception:
            description = ""
        detail = f" Telegram said: {description}." if description else ""
        raise TelegramPollingConflict(
            "Telegram refused getUpdates with a 409 conflict."
            + detail
            + " Either a webhook is registered for this bot - call deleteWebhook (or"
            " DELETE /channels/telegram/disconnect), or set TELEGRAM_POLLING_ENABLED=false"
            " to stay on the webhook - or another instance of this app is already polling"
            " the same bot, in which case stop the duplicate: one bot supports only one"
            " poller."
        )

    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram getUpdates error: {data.get('description', 'unknown')}")

    updates = data.get("result") or []
    next_offset = offset
    for update in updates:
        update_id = update.get("update_id")
        # Advance the offset even when routing fails, so one bad update cannot wedge
        # the loop. The failure is logged and deduplication keeps replays safe.
        if isinstance(update_id, int):
            next_offset = update_id + 1
        try:
            await asyncio.to_thread(route_update, app, tenant_id, update)
        except Exception:
            logger.exception("Failed to route polled Telegram update %s.", update_id)

    if updates:
        logger.info("Routed %s polled Telegram update(s) for tenant %s.", len(updates), tenant_id)
    return next_offset


def _register_command_menu(tenant_id: str) -> None:
    """Register the bot's ☰ command menu; never let it stop the worker from starting."""
    try:
        from api.telegram_menu import BOT_COMMANDS
        from core.channels import get_channel
        from db.base import SessionLocal

        with SessionLocal() as db:
            with activate_tenant(db, tenant_id):
                get_channel("telegram").set_my_commands(BOT_COMMANDS)
    except Exception as exc:
        logger.warning("Could not publish the Telegram command menu: %s", _redact_token(exc))


async def telegram_polling_worker(app: Any) -> None:
    """Background loop that ingests Telegram updates by long polling.

    Started from the application lifespan only when TELEGRAM_POLLING_ENABLED is true,
    which keeps the test suite and production deployments off this transport.
    """
    tenant_id = resolve_poll_tenant_id()
    token = await asyncio.to_thread(read_poll_token, tenant_id)
    if not token:
        logger.error(
            "Telegram polling is enabled but no bot token is configured for tenant %s. "
            "Set TELEGRAM_BOT_TOKEN in .env, or connect the bot via POST /channels/telegram/connect.",
            tenant_id,
        )
        return

    # Publish the command menu for bots that were configured by token rather than
    # through the connect endpoint, so the menu button is populated either way.
    await asyncio.to_thread(_register_command_menu, tenant_id)

    logger.info("Telegram polling worker started for tenant %s.", tenant_id)
    offset: int | None = None

    async with httpx.AsyncClient() as client:
        while True:
            try:
                offset = await poll_once(client, token, offset, app, tenant_id)
            except asyncio.CancelledError:
                logger.info("Telegram polling worker stopped.")
                raise
            except TelegramPollingConflict as exc:
                logger.error("%s", exc)
                await asyncio.sleep(_CONFLICT_BACKOFF_SECONDS)
            except httpx.TimeoutException:
                # Expected: an idle long poll simply returns no updates.
                continue
            except Exception as exc:
                logger.warning("Telegram polling iteration failed: %s", _redact_token(exc))
                await asyncio.sleep(_ERROR_BACKOFF_SECONDS)
