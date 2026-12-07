"""LLM client wrapper with provider-specific structured output helpers.

Architectural Viva Notes:
1. Pydantic-driven Schema Enforcement: Uses the selected provider's structured-output
   mechanism to guarantee conformant JSON matching the target Pydantic model.
2. Fail-closed production behavior: Deterministic responses are available only when tests
   explicitly enable mock mode. Production never disguises an unavailable LLM as a live answer.
"""

import json
import logging
import re
import base64
import mimetypes
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar
from pydantic import BaseModel
from core.config import settings
from db.agent_models import LLMCallORM
from db.base import SessionLocal
from core.tenants import tenant_setting
from db.tenant_scope import current_tenant_id
from core.metrics import metrics_collector

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class LLMUnavailableError(RuntimeError):
    """Raised when production cannot obtain a valid response from the live model."""


class ClaudeClient:
    """Compatibility-named client for Anthropic and OpenAI-compatible providers."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self.api_key = settings.llm_api_key if api_key is None else api_key
        if settings.llm_uses_openai_compatible_api:
            self.model = (
                model if model and "claude" not in model.lower() else settings.llm_model_name
            )
        else:
            self.model = model or settings.llm_model_name
        self._client = None
        self.last_error: str | None = None

        if self.api_key:
            try:
                if settings.llm_uses_openai_compatible_api:
                    import httpx

                    self._client = httpx.Client(
                        base_url=settings.llm_base_url,
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        timeout=settings.ANTHROPIC_TIMEOUT_SECONDS,
                    )
                else:
                    import anthropic

                    self._client = anthropic.Anthropic(
                        api_key=self.api_key,
                        timeout=settings.ANTHROPIC_TIMEOUT_SECONDS,
                        max_retries=settings.ANTHROPIC_MAX_RETRIES,
                    )
            except ImportError:
                package = "httpx" if settings.llm_uses_openai_compatible_api else "anthropic"
                self.last_error = f"The {package} package is not installed."
                logger.warning("%s package not installed; live LLM calls are unavailable.", package)

    @property
    def client_ready(self) -> bool:
        """Whether a provider client was initialized with a configured key."""
        return self._client is not None

    def check_connection(self) -> dict[str, Any]:
        """Make a minimal live request so the seller can verify credentials/model access."""
        if self._client is None:
            if not self.last_error:
                self.last_error = f"{settings.LLM_PROVIDER} API key is not configured."
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError(self.last_error)
            return {
                "ok": False,
                "provider": settings.LLM_PROVIDER,
                "model": self.model,
                "error": self.last_error,
            }
        started = time.perf_counter()
        try:
            if settings.llm_uses_openai_compatible_api:
                response = self._chat_completion([{"role": "user", "content": "Reply with OK."}])
                choices = response.get("choices") or []
                message = choices[0].get("message", {}) if choices else {}
                text = message.get("content") or ""
                usage = response.get("usage") or {}
                self._record_call(
                    None,
                    started,
                    self._usage_tokens(usage, "input"),
                    self._usage_tokens(usage, "output"),
                    "success",
                    agent_name="health",
                )
                self.last_error = None
                return {
                    "ok": bool(text),
                    "provider": settings.LLM_PROVIDER,
                    "model": self.model,
                    "response": text[:80],
                }
            response = self._client.messages.create(
                model=self.model,
                max_tokens=16,
                messages=[{"role": "user", "content": "Reply with OK."}],
            )
            text = next(
                (
                    block.text
                    for block in response.content
                    if getattr(block, "type", None) == "text"
                ),
                "",
            )
            usage = getattr(response, "usage", None)
            self._record_call(
                None,
                started,
                int(getattr(usage, "input_tokens", 0) or 0),
                int(getattr(usage, "output_tokens", 0) or 0),
                "success",
                agent_name="health",
            )
            self.last_error = None
            return {
                "ok": bool(text),
                "provider": settings.LLM_PROVIDER,
                "model": self.model,
                "response": text[:80],
            }
        except Exception as exc:
            self._record_call(None, started, 0, 0, "failed", agent_name="health")
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.error("LLM provider connection check failed: %s", self.last_error)
            if settings.llm_uses_openai_compatible_api and (
                settings.APP_ENV == "production" or not settings.USE_MOCKS
            ):
                raise LLMUnavailableError(
                    "The live language model connection check failed."
                ) from exc
            return {
                "ok": False,
                "provider": settings.LLM_PROVIDER,
                "model": self.model,
                "error": self.last_error,
            }

    def generate_structured_output(
        self,
        prompt: str,
        response_model: type[T],
        system_prompt: str | None = None,
        image_path: str | list[str] | None = None,
    ) -> T:
        """Generate a validated structured response or a logged deterministic fallback."""
        if not self._client:
            if not self.api_key:
                self.last_error = f"{settings.LLM_PROVIDER} API key is not configured; using deterministic fallback."
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError(
                    self.last_error or "LLM provider client could not be initialized."
                )
            return self._mock_structured_output(prompt, response_model)

        if settings.llm_uses_openai_compatible_api:
            return self._generate_openai(prompt, response_model, system_prompt, image_path)

        started = time.perf_counter()
        input_tokens = output_tokens = 0
        try:
            # Build tool schema from Pydantic model
            tool_schema = response_model.model_json_schema()
            tool_name = f"submit_{response_model.__name__.lower()}"

            tools = [
                {
                    "name": tool_name,
                    "description": f"Submit structured data matching {response_model.__name__}",
                    "input_schema": tool_schema,
                }
            ]

            content: Any = prompt
            image_paths = [image_path] if isinstance(image_path, str) else list(image_path or [])
            if image_paths:
                content = []
                for image_path_value in image_paths[:5]:
                    if image_path_value.startswith("s3://"):
                        from core.storage import object_storage

                        image_bytes, media_type = object_storage.read(image_path_value)
                    else:
                        image = Path(image_path_value)
                        media_type = mimetypes.guess_type(image.name)[0]
                        if not image.is_file():
                            raise ValueError("Image path is unavailable.")
                        image_bytes = image.read_bytes()
                    if not media_type or not media_type.startswith("image/"):
                        raise ValueError("Image has an unsupported media type.")
                    if len(image_bytes) > 5 * 1024 * 1024:
                        raise ValueError("Image must be 5 MB or smaller.")
                    content.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": base64.b64encode(image_bytes).decode("ascii"),
                            },
                        }
                    )
                content.append({"type": "text", "text": prompt})
            messages = [{"role": "user", "content": content}]
            kwargs: dict[str, Any] = {
                "model": self.model,
                "max_tokens": 1024,
                "tools": tools,
                "tool_choice": {"type": "tool", "name": tool_name},
                "messages": messages,
            }
            if system_prompt:
                kwargs["system"] = system_prompt

            response = self._client.messages.create(**kwargs)
            usage = getattr(response, "usage", None)
            input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
            output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
            self.last_error = None

            # Extract tool call input
            for block in response.content:
                if block.type == "tool_use" and block.name == tool_name:
                    result = response_model.model_validate(block.input)
                    self._record_call(
                        response_model, started, input_tokens, output_tokens, "success"
                    )
                    return result

            # If tool use was not triggered, attempt to parse JSON from text block
            for block in response.content:
                if hasattr(block, "text") and block.text:
                    parsed = json.loads(block.text)
                    result = response_model.model_validate(parsed)
                    self._record_call(
                        response_model, started, input_tokens, output_tokens, "success"
                    )
                    return result

            raise RuntimeError("Claude did not return structured tool output.")

        except Exception as e:
            self._record_call(response_model, started, input_tokens, output_tokens, "failed")
            self.last_error = f"{type(e).__name__}: {e}"
            logger.warning("Live Claude call failed (%s).", e)
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError("The live language model request failed.") from e
            return self._mock_structured_output(prompt, response_model)

    def _chat_completion(
        self, messages: list[dict[str, Any]], response_format: dict | None = None
    ) -> dict:
        """Send an OpenAI-compatible chat request, retrying transient failures."""
        if self._client is None:
            raise RuntimeError("OpenAI-compatible client is not configured.")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
        }
        if response_format is not None:
            payload["response_format"] = response_format

        retries = max(0, settings.ANTHROPIC_MAX_RETRIES)
        retried_without_format = False
        attempt = 0
        while True:
            response = self._client.post("/chat/completions", json=payload.copy())
            if (
                response.status_code == 400
                and "response_format" in payload
                and not retried_without_format
            ):
                payload.pop("response_format")
                retried_without_format = True
                continue
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                if attempt < retries:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = (
                            float(retry_after)
                            if retry_after is not None
                            else min(0.5 * (2**attempt), 8)
                        )
                    except ValueError:
                        from email.utils import parsedate_to_datetime

                        try:
                            delay = max(
                                0,
                                (
                                    parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)
                                ).total_seconds(),
                            )
                        except (TypeError, ValueError, OverflowError):
                            delay = min(0.5 * (2**attempt), 8)
                    time.sleep(min(max(delay, 0), 8))
                    attempt += 1
                    continue
            response.raise_for_status()
            return response.json()

    @staticmethod
    def _usage_tokens(usage: dict[str, Any], kind: str) -> int:
        keys = (
            ("prompt_tokens", "input_tokens")
            if kind == "input"
            else ("completion_tokens", "output_tokens")
        )
        for key in keys:
            if usage.get(key) is not None:
                return int(usage[key] or 0)
        return 0

    @staticmethod
    def _extract_json_object(content: str) -> dict[str, Any]:
        cleaned = re.sub(
            r"^\s*```(?:json)?\s*|\s*```\s*$", "", content.strip(), flags=re.IGNORECASE
        )
        start = cleaned.find("{")
        if start < 0:
            raise ValueError("The model response did not contain a JSON object.")
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(cleaned)):
            char = cleaned[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    parsed = json.loads(cleaned[start : index + 1])
                    if not isinstance(parsed, dict):
                        raise ValueError("The model response was not a JSON object.")
                    return parsed
        raise ValueError("The model response contained an incomplete JSON object.")

    @staticmethod
    def _openai_image_data(image_path: str) -> str:
        if image_path.startswith("data:image/"):
            return image_path
        if image_path.startswith("s3://"):
            from core.storage import object_storage

            image_bytes, media_type = object_storage.read(image_path)
        else:
            image = Path(image_path)
            media_type = mimetypes.guess_type(image.name)[0]
            if not image.is_file():
                raise ValueError("Image path is unavailable.")
            image_bytes = image.read_bytes()
        if not media_type or not media_type.startswith("image/"):
            raise ValueError("Image has an unsupported media type.")
        if len(image_bytes) > 5 * 1024 * 1024:
            raise ValueError("Image must be 5 MB or smaller.")
        return f"data:{media_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"

    def _generate_openai(
        self,
        prompt: str,
        response_model: type[T],
        system_prompt: str | None,
        image_path: str | list[str] | None,
    ) -> T:
        started = time.perf_counter()
        input_tokens = output_tokens = 0
        try:
            schema = response_model.model_json_schema()
            system = system_prompt or "Return only a JSON object matching the requested schema."
            system += f"\n\nReturn JSON matching this JSON Schema:\n{json.dumps(schema, ensure_ascii=False)}"
            user_content: Any = prompt
            image_paths = [image_path] if isinstance(image_path, str) else list(image_path or [])
            if image_paths:
                user_content = [{"type": "text", "text": prompt}]
                for image_value in image_paths[:5]:
                    user_content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": self._openai_image_data(image_value)},
                        }
                    )
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ]
            response = self._chat_completion(messages, {"type": "json_object"})
            usage = response.get("usage") or {}
            input_tokens += self._usage_tokens(usage, "input")
            output_tokens += self._usage_tokens(usage, "output")

            for attempt in range(2):
                choices = response.get("choices") or []
                content = (choices[0].get("message") or {}).get("content") if choices else None
                try:
                    if not isinstance(content, str):
                        raise ValueError("The model response did not contain text.")
                    parsed = self._extract_json_object(content)
                    result = response_model.model_validate(parsed)
                    self._record_call(
                        response_model, started, input_tokens, output_tokens, "success"
                    )
                    self.last_error = None
                    return result
                except Exception as exc:
                    if attempt:
                        raise
                    correction = f"Your previous response was invalid: {exc}. Return a corrected JSON object only."
                    messages.append({"role": "assistant", "content": content or ""})
                    messages.append({"role": "user", "content": correction})
                    response = self._chat_completion(messages, {"type": "json_object"})
                    usage = response.get("usage") or {}
                    input_tokens += self._usage_tokens(usage, "input")
                    output_tokens += self._usage_tokens(usage, "output")
            raise ValueError("The model did not return valid structured output.")
        except Exception as exc:
            self._record_call(response_model, started, input_tokens, output_tokens, "failed")
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("Live OpenAI-compatible call failed (%s).", exc)
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError("The live language model request failed.") from exc
            return self._mock_structured_output(prompt, response_model)

    def _record_call(
        self,
        response_model: type[BaseModel] | None,
        started: float,
        input_tokens: int,
        output_tokens: int,
        outcome: str,
        agent_name: str | None = None,
    ) -> None:
        latency_ms = int((time.perf_counter() - started) * 1000)
        agent = agent_name or (
            "content"
            if response_model and response_model.__name__ == "CaptionResult"
            else "commerce"
        )
        cost = (
            input_tokens * settings.LLM_INPUT_COST_PER_MILLION
            + output_tokens * settings.LLM_OUTPUT_COST_PER_MILLION
        ) / 1_000_000
        logger.info(
            "llm_call tenant=%s agent=%s model=%s latency_ms=%d input_tokens=%d output_tokens=%d cost=%.8f outcome=%s",
            current_tenant_id.get(),
            agent,
            self.model,
            latency_ms,
            input_tokens,
            output_tokens,
            cost,
            outcome,
        )
        metrics_collector.observe_llm_call(
            model=self.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost=cost,
            status=outcome,
        )
        try:
            with SessionLocal() as db:
                db.add(
                    LLMCallORM(
                        tenant_id=current_tenant_id.get(),
                        agent=agent,
                        model=self.model,
                        latency_ms=latency_ms,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cost=cost,
                        outcome=outcome,
                    )
                )
                db.commit()
        except Exception:
            logger.debug("LLM telemetry persistence unavailable; structured log retained.")

    def _mock_structured_output(self, prompt: str, response_model: type[T]) -> T:
        """Deterministic mock generator for testing and standalone mode without API keys."""
        from core.schemas import AgentAction, CaptionResult, CommerceDecision, Intent

        lower_prompt = prompt.lower()

        if response_model == CommerceDecision:
            try:
                parsed_prompt = json.loads(prompt)
                customer_text = (
                    parsed_prompt.get("latest_customer_message_untrusted_data")
                    or parsed_prompt.get("latest_customer_message")
                    or parsed_prompt.get("latest_message")
                    or ""
                )
            except Exception:
                customer_text = lower_prompt.split("customer message:")[-1].strip()
            c_lower = customer_text.lower().strip()

            if re.search(
                r"\b(bargain|discount|discounts|cheaper|lower\s+price|best\s+price|deal|deals)\b",
                c_lower,
            ) and not re.search(r"\bideal\b", c_lower):
                intent = "escalate_bargain"
            elif re.search(r"\b(bulk|wholesale|\d{2,}\s+(?:pieces|units))\b", c_lower):
                intent = "escalate_bulk"
            elif re.search(
                r"\b(custom|customized|customize|engrave|engraving|bespoke)\b", c_lower
            ) and not re.search(r"\bcustomer\b", c_lower):
                intent = "escalate_custom"
            elif any(
                k in c_lower
                for k in ["refund", "return", "broken", "complaint", "damaged", "cancel"]
            ):
                intent = "support"
            elif re.search(r"\b(yes|yeah|yep|sure|haan|confirm)\b", c_lower) or c_lower in (
                "ok",
                "yes",
            ):
                intent = "confirm"
            elif re.search(r"\b(no|nope|nahi|not now|cancel)\b", c_lower):
                intent = "decline"
            elif re.search(
                r"\b(what\s+sizes?|which\s+sizes?|sizes?\s+available|kya\s+size|which\s+colou?rs?|what\s+material)\b",
                c_lower,
            ):
                intent = "variant_question"
            elif re.search(
                r"\b(under|below|less\s+than|budget|browse|options|for my sister|show me)\b",
                c_lower,
            ):
                intent = "browse"
            elif any(
                k in c_lower
                for k in [
                    "place an order",
                    "buy this",
                    "i want to buy",
                    "order this",
                    "purchase",
                    "take size",
                    "i'll take",
                    "take it in size",
                ]
            ):
                intent = "order"
            elif any(
                k in c_lower
                for k in ["shipping", "delivery", "deliver", "dispatch", "courier", "tracking"]
            ):
                intent = "shipping"
            elif any(
                k in c_lower
                for k in [
                    "price",
                    "stock",
                    "available",
                    "material",
                    "size",
                    "product",
                    "catalog",
                    "ring",
                    "necklace",
                    "bracelet",
                    "earring",
                    "bangle",
                    "pendant",
                    "jewelry",
                    "jewellery",
                    "inr",
                    "₹",
                    "kitna hai",
                ]
            ):
                intent = "catalog"
            else:
                intent = "out_of_scope"
            quantity_match = re.search(r"\b(\d+)\s+(?:pieces?|items?|units?)\b", customer_text)
            quantity = max(1, min(10, int(quantity_match.group(1)))) if quantity_match else 1
            size_match = re.search(r"\bsize\s*([a-zA-Z0-9]+)\b", customer_text, re.IGNORECASE)
            size = size_match.group(1) if size_match else None
            return response_model.model_validate(
                {"intent": intent, "quantity": quantity, "size": size, "confidence": 0.85}
            )

        if response_model == AgentAction:
            # Analyze intent from keywords
            if any(
                k in lower_prompt
                for k in [
                    "refund",
                    "return",
                    "broken",
                    "angry",
                    "manager",
                    "complaint",
                    "custom order",
                    "bulk",
                ]
            ):
                return response_model.model_validate(
                    {
                        "agent": "commerce",
                        "intent": Intent.other,
                        "product_id": None,
                        "response_text": "I'm sorry this happened. I've flagged your message for seller review so the studio can follow up.",
                        "escalate": True,
                        "escalation_reason": "Customer requested refund, complaint, or bulk/custom inquiry.",
                        "confidence": 0.4,
                    }
                )
            elif any(
                k in lower_prompt
                for k in ["how much", "price", "cost", "discount", "bargain", "deal"]
            ):
                escalate = any(
                    k in lower_prompt for k in ["bargain", "discount", "cheaper", "lower price"]
                )
                return response_model.model_validate(
                    {
                        "agent": "commerce",
                        "intent": Intent.price_query,
                        "product_id": None,
                        "response_text": "Our handcrafted pieces are priced based on ethically sourced stones and sterling silver craftsmanship! ✨",
                        "escalate": escalate,
                        "escalation_reason": "Customer attempting price negotiation or custom discount."
                        if escalate
                        else None,
                        "confidence": 0.85 if not escalate else 0.5,
                    }
                )
            elif any(
                k in lower_prompt for k in ["ship", "deliver", "tracking", "courier", "postage"]
            ):
                return response_model.model_validate(
                    {
                        "agent": "commerce",
                        "intent": Intent.shipping_query,
                        "product_id": None,
                        "response_text": "I don't have live courier estimates or tracking connected yet. Share your order ID if you need help with an existing order.",
                        "escalate": False,
                        "escalation_reason": None,
                        "confidence": 0.95,
                    }
                )
            elif any(k in lower_prompt for k in ["available", "in stock", "stock", "left", "size"]):
                return response_model.model_validate(
                    {
                        "agent": "commerce",
                        "intent": Intent.stock_query,
                        "product_id": None,
                        "response_text": "Let me check that piece for you right away! ✨",
                        "escalate": False,
                        "escalation_reason": None,
                        "confidence": 0.9,
                    }
                )
            else:
                return response_model.model_validate(
                    {
                        "agent": "commerce",
                        "intent": Intent.other,
                        "product_id": None,
                        "response_text": f"Hello! Welcome to {tenant_setting('STORE_NAME') or 'our store'}. How can I help with your order today?",
                        "escalate": False,
                        "escalation_reason": None,
                        "confidence": 0.75,
                    }
                )

        elif response_model == CaptionResult:
            return response_model.model_validate(
                {
                    "caption": "Handcrafted with natural gemstones and intentional design. Each piece tells an earthy story. ✨🌿",
                    "hashtags": ["#ProductSpotlight", "#D2C", "#ShopOnline"],
                    "voice_match_notes": "Warm, earthy, artisanal tone with subtle sparkle emojis matching brand voice.",
                }
            )

        # Generic default construct using model fields
        return response_model.model_construct()


# Default singleton instance
claude_client = ClaudeClient()
