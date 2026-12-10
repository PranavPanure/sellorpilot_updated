"""Pluggable Channel interface and adapters for customer messaging platforms.

Supported channels:
- WhatsApp (via Meta Cloud API)
- Instagram (via Meta Graph API)
- Website (direct session chat)
- Telegram (via Telegram Bot API)
"""

from __future__ import annotations

import logging
import re
import time
from datetime import timedelta
from typing import Any, Protocol, runtime_checkable

import httpx
from starlette.requests import Request

from core.meta import meta_cloud
from core.schemas import IncomingMessage
from core.tenants import tenant_setting
from core.time import utcnow
from db.conversation_models import ConversationORM

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def _redact_token(text: str) -> str:
    """Mask Telegram bot tokens in URLs or error messages."""
    return re.sub(r"/bot[^/]+/", "/bot[REDACTED]/", str(text))


class TelegramProviderError(RuntimeError):
    """Telegram Bot API could not accept or deliver a messaging event."""


def split_telegram_message(text: str, limit: int = 4096) -> list[str]:
    """Split text exceeding Telegram's 4096-character limit preserving boundaries."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        # Try to split at double newline (paragraph boundary)
        split_idx = remaining.rfind("\n\n", 0, limit)
        if split_idx == -1 or split_idx < limit // 2:
            # Try to split at single newline
            split_idx = remaining.rfind("\n", 0, limit)
        if split_idx == -1 or split_idx < limit // 2:
            # Try to split at space
            split_idx = remaining.rfind(" ", 0, limit)
        if split_idx == -1 or split_idx < limit // 2:
            # Force hard split if no boundary found
            split_idx = limit

        chunk = remaining[:split_idx].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_idx:].strip()

    if remaining:
        chunks.append(remaining)
    return chunks


@runtime_checkable
class Channel(Protocol):
    """Protocol defining the pluggable Channel adapter interface."""

    name: str
    supports_buttons: bool

    async def verify_inbound(self, request: Request, **kwargs: Any) -> bool:
        """Verify authenticity, signatures, or secret tokens for inbound webhook request."""
        ...

    async def parse_inbound(self, request: Request, **kwargs: Any) -> list[IncomingMessage]:
        """Parse request body and extract normalized IncomingMessage objects."""
        ...

    def send_text(self, recipient_id: str, text: str) -> dict[str, Any]:
        """Deliver plain text message to recipient on this channel."""
        ...

    def send_buttons(
        self,
        recipient_id: str,
        text: str,
        buttons: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Deliver text with interactive inline buttons."""
        ...

    def reply_window_rules(self, conversation: ConversationORM) -> dict[str, Any]:
        """Return reply window rules (e.g. Meta 24h rule, Telegram open window)."""
        ...


class MetaChannel:
    """Channel adapter for Meta platforms (WhatsApp & Instagram)."""

    def __init__(self, platform: str):
        if platform not in ("whatsapp", "instagram"):
            raise ValueError(f"Unsupported Meta platform: {platform}")
        self.name = platform
        self.supports_buttons = False

    async def verify_inbound(self, request: Request, **kwargs: Any) -> bool:
        signature = request.headers.get("X-Hub-Signature-256")
        body = await request.body()
        return meta_cloud.verify_signature(body, signature)

    async def parse_inbound(self, request: Request, **kwargs: Any) -> list[IncomingMessage]:
        body = await request.body()
        import json
        payload = json.loads(body)
        return [
            msg for msg in meta_cloud.incoming_messages(payload)
            if msg.channel == self.name
        ]

    def send_text(self, recipient_id: str, text: str) -> dict[str, Any]:
        return meta_cloud.send_text(self.name, recipient_id, text)

    def send_buttons(
        self,
        recipient_id: str,
        text: str,
        buttons: list[dict[str, str]],
    ) -> dict[str, Any]:
        # Meta plain text fallback formatting buttons as numbered choices
        button_text = "\n".join(f"• {b.get('text', '')}" for b in buttons if b.get("text"))
        full_text = f"{text}\n\n{button_text}" if button_text else text
        return self.send_text(recipient_id, full_text)

    def reply_window_rules(self, conversation: ConversationORM) -> dict[str, Any]:
        now = utcnow()
        ref_time = conversation.last_customer_message_at or conversation.created_at
        expires_at = ref_time + timedelta(hours=24)
        seconds_remaining = int((expires_at - now).total_seconds())
        remaining_hours = max(0, int(seconds_remaining / 3600)) if seconds_remaining > 0 else 0

        if seconds_remaining > 0:
            return {
                "channel": conversation.channel,
                "is_open": True,
                "can_reply": True,
                "reply_allowed": True,
                "can_send_template": (conversation.channel == "whatsapp"),
                "template_required": False,
                "expires_at": expires_at.isoformat(),
                "seconds_remaining": seconds_remaining,
                "remaining_hours": remaining_hours,
                "reason": None,
            }
        else:
            return {
                "channel": conversation.channel,
                "is_open": False,
                "can_reply": False,
                "reply_allowed": False,
                "can_send_template": (conversation.channel == "whatsapp"),
                "template_required": (conversation.channel == "whatsapp"),
                "expires_at": expires_at.isoformat(),
                "seconds_remaining": 0,
                "remaining_hours": 0,
                "reason": "Meta 24-hour customer service window is closed. Freeform replies are not permitted until the customer messages again. WhatsApp approved template messages may still be sent.",
            }



class WebsiteChannel:
    """Channel adapter for Website chat sessions."""

    def __init__(self) -> None:
        self.name = "website"
        self.supports_buttons = False

    async def verify_inbound(self, request: Request, **kwargs: Any) -> bool:
        return True

    async def parse_inbound(self, request: Request, **kwargs: Any) -> list[IncomingMessage]:
        body = await request.body()
        import json
        payload = json.loads(body)
        return [IncomingMessage.model_validate(payload)]

    def send_text(self, recipient_id: str, text: str) -> dict[str, Any]:
        return {"status": "sent", "channel": "website", "recipient_id": recipient_id}

    def send_buttons(
        self,
        recipient_id: str,
        text: str,
        buttons: list[dict[str, str]],
    ) -> dict[str, Any]:
        button_text = "\n".join(f"• {b.get('text', '')}" for b in buttons if b.get("text"))
        full_text = f"{text}\n\n{button_text}" if button_text else text
        return self.send_text(recipient_id, full_text)

    def reply_window_rules(self, conversation: ConversationORM) -> dict[str, Any]:
        return {
            "channel": "website",
            "is_open": True,
            "can_reply": True,
            "reply_allowed": True,
            "expires_at": None,
            "seconds_remaining": None,
            "remaining_hours": None,
            "reason": None,
        }


class TelegramChannel:
    """Channel adapter for Telegram Bot API with inline buttons and message chunking."""

    def __init__(self) -> None:
        self.name = "telegram"
        self.supports_buttons = True

    @staticmethod
    def _get_token() -> str:
        token = tenant_setting("TELEGRAM_BOT_TOKEN")
        if not token:
            raise TelegramProviderError("Telegram bot token is not configured for this tenant.")
        return token

    @staticmethod
    def _api_url(method: str, token: str) -> str:
        return f"https://api.telegram.org/bot{token}/{method}"

    def _post(self, method: str, payload: dict[str, Any], retries: int = 3) -> dict[str, Any]:
        token = self._get_token()
        url = self._api_url(method, token)

        for attempt in range(retries):
            try:
                response = httpx.post(url, json=payload, timeout=15)
                if response.status_code == 429:
                    # Telegram rate limiting with retry_after
                    retry_after = 1
                    try:
                        data = response.json() if hasattr(response, "json") else {}
                        if isinstance(data, dict):
                            retry_after = int(data.get("parameters", {}).get("retry_after", 1))
                    except Exception as parse_exc:
                        logger.debug("Could not parse retry_after from provider response: %s", type(parse_exc).__name__)
                    if attempt < retries - 1:
                        sleep_time = min(retry_after, 5)
                        logger.warning("Telegram rate limit hit. Retrying after %s seconds (attempt %s/%s)", sleep_time, attempt + 1, retries)
                        time.sleep(sleep_time)
                        continue
                    raise TelegramProviderError(f"Telegram rate limit exceeded: retry after {retry_after}s")

                response.raise_for_status()
                data = response.json()
                if not data.get("ok"):
                    desc = data.get("description", "Unknown error")
                    raise TelegramProviderError(f"Telegram API {method} error: {desc}")
                return data
            except httpx.HTTPError as exc:
                clean_msg = _redact_token(str(exc))
                if attempt == retries - 1:
                    raise TelegramProviderError(f"Telegram {method} request failed: {clean_msg}") from None
                time.sleep(1)

        raise TelegramProviderError(f"Telegram {method} failed after {retries} retries.")

    async def verify_inbound(self, request: Request, **kwargs: Any) -> bool:
        expected = tenant_setting("TELEGRAM_SECRET_TOKEN")
        if not expected:
            return False
        header = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if not header:
            return False
        import secrets
        return secrets.compare_digest(header, expected)

    async def parse_inbound(self, request: Request, **kwargs: Any) -> list[IncomingMessage]:
        body = await request.body()
        import json
        payload = json.loads(body)
        messages: list[IncomingMessage] = []

        message_obj = payload.get("message")
        if message_obj:
            chat = message_obj.get("chat", {})
            chat_type = chat.get("type")
            # Ignore group chats
            if chat_type in ("group", "supergroup", "channel"):
                return []

            chat_id = str(chat.get("id"))
            text = message_obj.get("text", "")
            msg_id = str(message_obj.get("message_id"))

            if text and chat_id:
                messages.append(IncomingMessage(
                    message_id=msg_id,
                    customer_id=chat_id,
                    channel="telegram",
                    text=text,
                    has_media=bool(message_obj.get("photo") or message_obj.get("document")),
                    timestamp=utcnow(),
                ))
        return messages

    def send_text(self, recipient_id: str, text: str) -> dict[str, Any]:
        chunks = split_telegram_message(text, limit=4096)
        last_result: dict[str, Any] = {}
        for chunk in chunks:
            payload = {
                "chat_id": recipient_id,
                "text": chunk,
            }
            last_result = self._post("sendMessage", payload)
        return last_result

    def send_buttons(
        self,
        recipient_id: str,
        text: str,
        buttons: list[dict[str, str]],
    ) -> dict[str, Any]:
        chunks = split_telegram_message(text, limit=4096)

        # Build inline keyboard rows
        keyboard: list[list[dict[str, str]]] = []
        size_row: list[dict[str, str]] = []

        pair_row: list[dict[str, str]] = []

        def flush_rows() -> None:
            nonlocal size_row, pair_row
            if size_row:
                keyboard.append(size_row)
                size_row = []
            if pair_row:
                keyboard.append(pair_row)
                pair_row = []

        for btn in buttons:
            label = btn.get("text", "")
            data = btn.get("callback_data", "")
            item = {"text": label, "callback_data": data}
            if data.startswith("size:"):
                if pair_row:
                    keyboard.append(pair_row)
                    pair_row = []
                size_row.append(item)
                if len(size_row) == 3:
                    keyboard.append(size_row)
                    size_row = []
            elif data.startswith(("menu:", "stock:")):
                if size_row:
                    keyboard.append(size_row)
                    size_row = []
                pair_row.append(item)
                if len(pair_row) == 2:
                    keyboard.append(pair_row)
                    pair_row = []
            else:
                flush_rows()
                keyboard.append([item])

        flush_rows()

        # Send leading chunks as plain text if split, attach keyboard to the last chunk
        for chunk in chunks[:-1]:
            self._post("sendMessage", {"chat_id": recipient_id, "text": chunk})

        final_chunk = chunks[-1] if chunks else text
        payload = {
            "chat_id": recipient_id,
            "text": final_chunk,
            "reply_markup": {"inline_keyboard": keyboard},
        }
        return self._post("sendMessage", payload)

    def send_typing(self, recipient_id: str) -> dict[str, Any]:
        """Show "typing..." in the chat while a turn is being worked out.

        Telegram clears the indicator after about five seconds or when the next
        message lands, so a slow turn calls this repeatedly. Never raises: a missing
        indicator must not cost the customer their reply.
        """
        try:
            return self._post("sendChatAction", {"chat_id": recipient_id, "action": "typing"})
        except Exception as exc:
            logger.debug("Could not send Telegram typing indicator: %s", exc)
            return {"ok": False, "error": type(exc).__name__}

    def set_my_commands(self, commands: list[dict[str, str]]) -> dict[str, Any]:
        """Publish the bot's command list, shown behind Telegram's menu button.

        Failing to register the menu must never fail the seller's connect flow, so
        transport errors are logged and reported rather than raised.
        """
        try:
            result = self._post("setMyCommands", {"commands": commands})
            self._post("setChatMenuButton", {"menu_button": {"type": "commands"}})
            return result
        except Exception as exc:
            logger.warning("Could not register Telegram command menu: %s", exc)
            return {"ok": False, "error": type(exc).__name__}

    def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> dict[str, Any]:
        """Acknowledge a Telegram button callback query so the loading spinner stops."""
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        try:
            return self._post("answerCallbackQuery", payload)
        except Exception as exc:
            logger.warning("Could not answer Telegram callback query %s: %s", callback_query_id, exc)
            return {"ok": False}

    def reply_window_rules(self, conversation: ConversationORM) -> dict[str, Any]:
        return {
            "channel": "telegram",
            "is_open": True,
            "can_reply": True,
            "reply_allowed": True,
            "expires_at": None,
            "seconds_remaining": None,
            "remaining_hours": None,
            "reason": None,
        }


_channel_registry: dict[str, Channel] = {
    "whatsapp": MetaChannel("whatsapp"),
    "instagram": MetaChannel("instagram"),
    "website": WebsiteChannel(),
    "telegram": TelegramChannel(),
}


def register_channel(name: str, adapter: Channel) -> None:
    """Register or override a channel adapter."""
    _channel_registry[name] = adapter


def get_channel(channel_name: str) -> Channel:
    """Resolve a channel adapter by platform name."""
    if channel_name not in _channel_registry:
        raise ValueError(f"No channel adapter registered for '{channel_name}'")
    return _channel_registry[channel_name]
