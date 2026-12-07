"""Meta Cloud API transport for Instagram messaging and WhatsApp messages."""

import hashlib
import hmac
from typing import Any

import httpx
import logging

from core.config import settings
from core.schemas import IncomingMessage
from core.tenants import tenant_setting

logger = logging.getLogger(__name__)


class MetaProviderError(RuntimeError):
    """Meta could not accept or deliver a messaging event."""


class MetaCloudAPI:
    @property
    def webhook_configured(self) -> bool:
        return bool(settings.META_APP_SECRET and settings.META_WEBHOOK_VERIFY_TOKEN)

    def verify_signature(self, body: bytes, signature: str | None) -> bool:
        app_secret = settings.META_APP_SECRET
        if not app_secret or not signature or not signature.startswith("sha256="):
            return False
        expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature.removeprefix("sha256="))

    @staticmethod
    def _graph_url(resource: str) -> str:
        version = tenant_setting("META_GRAPH_API_VERSION") or settings.META_GRAPH_API_VERSION
        return f"https://graph.facebook.com/{version}/{resource}"

    def send_text(self, channel: str, recipient_id: str, text: str) -> dict[str, Any]:
        access_token = tenant_setting("META_ACCESS_TOKEN")
        if not access_token:
            raise MetaProviderError("Meta access token is not configured.")
        if channel == "whatsapp":
            phone_number_id = tenant_setting("META_WHATSAPP_PHONE_NUMBER_ID")
            if not phone_number_id:
                raise MetaProviderError("WhatsApp phone number ID is not configured.")
            resource = f"{phone_number_id}/messages"
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": recipient_id,
                "type": "text",
                "text": {"preview_url": False, "body": text},
            }
        elif channel == "instagram":
            page_id = tenant_setting("META_INSTAGRAM_PAGE_ID")
            if not page_id:
                raise MetaProviderError("Instagram page ID is not configured.")
            resource = f"{page_id}/messages"
            payload = {"recipient": {"id": recipient_id}, "message": {"text": text}}
        else:
            raise MetaProviderError("Unsupported Meta messaging channel.")
        try:
            response = httpx.post(
                self._graph_url(resource),
                headers={"Authorization": f"Bearer {access_token}"},
                json=payload,
                timeout=15,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MetaProviderError(f"Meta could not deliver the {channel} reply.") from exc

    def send_whatsapp_template(
        self,
        recipient_id: str,
        body_text: str = "",
        *,
        template_name: str | None = None,
        language_code: str | None = None,
        components: list[dict[str, Any]] | None = None,
        parameters: list[str] | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        chosen_template = template_name or tenant_setting("WHATSAPP_APPROVED_TEMPLATE")
        if not chosen_template:
            raise MetaProviderError("An approved WhatsApp template is not configured.")
        access_token = tenant_setting("META_ACCESS_TOKEN")
        phone_number_id = tenant_setting("META_WHATSAPP_PHONE_NUMBER_ID")
        if not access_token or not phone_number_id:
            raise MetaProviderError("WhatsApp credentials are not configured.")

        lang = language_code or tenant_setting("WHATSAPP_TEMPLATE_LANGUAGE") or "en"
        template: dict[str, Any] = {
            "name": chosen_template,
            "language": {"code": lang},
        }

        if components:
            template["components"] = components
        elif parameters:
            if isinstance(parameters, list):
                template["components"] = [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": str(p)[:1000]} for p in parameters],
                    }
                ]
            elif isinstance(parameters, dict):
                template["components"] = [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": f"{k}: {v}"[:1000]}
                            for k, v in parameters.items()
                        ],
                    }
                ]
        elif body_text:
            template["components"] = [
                {"type": "body", "parameters": [{"type": "text", "text": body_text[:1000]}]}
            ]

        payload = {
            "messaging_product": "whatsapp",
            "to": recipient_id,
            "type": "template",
            "template": template,
        }
        try:
            response = httpx.post(
                self._graph_url(f"{phone_number_id}/messages"),
                headers={"Authorization": f"Bearer {access_token}"},
                json=payload,
                timeout=15,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MetaProviderError("WhatsApp template delivery failed.") from exc

    def recent_instagram_media(self, limit: int = 100) -> list[dict[str, Any]]:
        access_token = tenant_setting("META_ACCESS_TOKEN")
        page_id = tenant_setting("META_INSTAGRAM_PAGE_ID")
        if not access_token or not page_id:
            raise MetaProviderError("Instagram credentials are not configured.")
        try:
            response = httpx.get(
                self._graph_url(f"{page_id}/media"),
                headers={"Authorization": f"Bearer {access_token}"},
                params={"fields": "id,caption,media_type,permalink,timestamp", "limit": limit},
                timeout=15,
            )
            response.raise_for_status()
            return response.json().get("data", [])
        except (httpx.HTTPError, ValueError) as exc:
            raise MetaProviderError("Instagram media could not be fetched.") from exc

    def publish_instagram_image(self, image_url: str, caption: str) -> str:
        """Publish only a seller-approved, publicly accessible image URL."""
        access_token = tenant_setting("META_ACCESS_TOKEN")
        page_id = tenant_setting("META_INSTAGRAM_PAGE_ID")
        if not access_token or not page_id:
            raise MetaProviderError("Instagram credentials are not configured.")
        try:
            create = httpx.post(
                self._graph_url(f"{page_id}/media"),
                headers={"Authorization": f"Bearer {access_token}"},
                data={"image_url": image_url, "caption": caption},
                timeout=20,
            )
            create.raise_for_status()
            container_id = create.json().get("id")
            if not container_id:
                raise MetaProviderError("Instagram did not return a media container.")
            publish = httpx.post(
                self._graph_url(f"{page_id}/media_publish"),
                headers={"Authorization": f"Bearer {access_token}"},
                data={"creation_id": container_id},
                timeout=20,
            )
            publish.raise_for_status()
            media_id = publish.json().get("id")
            if not media_id:
                raise MetaProviderError("Instagram did not return a published media ID.")
            return str(media_id)
        except httpx.HTTPError as exc:
            raise MetaProviderError("Instagram could not publish the approved draft.") from exc

    @staticmethod
    def incoming_messages(payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize WhatsApp and Instagram text-message webhook events."""
        result: list[IncomingMessage] = []
        for entry in payload.get("entry", []):
            # WhatsApp Business Platform webhook shape.
            for change in entry.get("changes", []):
                value = change.get("value", {})
                for message in value.get("messages", []):
                    text = message.get("text", {}).get("body")
                    is_media = bool(
                        message.get("image")
                        or message.get("video")
                        or message.get("audio")
                        or message.get("document")
                        or message.get("sticker")
                    )
                    if not text and is_media:
                        text = "Customer sent a media attachment."
                    sender = message.get("from")
                    message_id = message.get("id")
                    if text and sender and message_id:
                        result.append(
                            IncomingMessage(
                                message_id=message_id,
                                customer_id=sender,
                                channel="whatsapp",
                                text=text,
                                has_media=is_media,
                            )
                        )
            # Instagram professional account messaging webhook shape.
            for event in entry.get("messaging", []):
                message = event.get("message", {})
                sender = event.get("sender", {}).get("id")
                message_id = message.get("mid")
                text = message.get("text")
                attachments = message.get("attachments", [])
                is_media = bool(attachments)
                if not text and is_media:
                    text = "Customer sent a media attachment."
                if text and sender and message_id and not message.get("is_echo"):
                    result.append(
                        IncomingMessage(
                            message_id=message_id,
                            customer_id=sender,
                            channel="instagram",
                            text=text,
                            has_media=is_media,
                        )
                    )
        return result


meta_cloud = MetaCloudAPI()
