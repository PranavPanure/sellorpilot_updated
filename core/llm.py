"""Multi-provider LLM Client Wrapper with Structured Output Helper.

Architectural Viva Notes:
1. Pydantic-driven Schema Enforcement: Uses the target Pydantic model's JSON Schema to
   guarantee conformant structured JSON output from whichever LLM provider is configured.
2. Fail-closed production behavior: Deterministic responses are available only when tests
   explicitly enable mock mode. Production never disguises an unavailable LLM as a live answer.
3. Provider-agnostic: Supports Anthropic Claude and Google Gemini, falling back to
   deterministic mock mode when no API key is available.
"""

import json
import logging
import re
import base64
import mimetypes
import time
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


def load_prompt_images(image_path: str | list[str] | None) -> list[tuple[bytes, str]]:
    """Read at most five prompt images as (bytes, media type), from disk or object storage.

    Shared by both providers so the rules they rely on - a supported image media type and
    the per-image size ceiling the APIs enforce - cannot drift apart between them.
    """
    image_paths = [image_path] if isinstance(image_path, str) else list(image_path or [])
    images: list[tuple[bytes, str]] = []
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
        images.append((image_bytes, media_type))
    return images


class ClaudeClient:
    """Wrapper around Anthropic's Claude API supporting structured outputs."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self.api_key = settings.ANTHROPIC_API_KEY if api_key is None else api_key
        self.model = model or settings.ANTHROPIC_MODEL
        self._client = None
        self.last_error: str | None = None

        if self.api_key:
            try:
                import anthropic
                self._client = anthropic.Anthropic(
                    api_key=self.api_key,
                    timeout=settings.ANTHROPIC_TIMEOUT_SECONDS,
                    max_retries=settings.ANTHROPIC_MAX_RETRIES,
                )
            except ImportError:
                self.last_error = "The anthropic package is not installed."
                logger.warning("anthropic package not installed; live LLM calls are unavailable.")

    @property
    def client_ready(self) -> bool:
        """Whether the Anthropic SDK client was initialized with a configured key."""
        return self._client is not None

    def check_connection(self) -> dict[str, Any]:
        """Make a minimal live request so the seller can verify credentials/model access."""
        if self._client is None:
            if not self.last_error:
                self.last_error = "Anthropic API key is not configured."
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError(self.last_error)
            return {"ok": False, "model": self.model, "error": self.last_error}
        started = time.perf_counter()
        try:
            response = self._client.messages.create(
                model=self.model,
                max_tokens=16,
                messages=[{"role": "user", "content": "Reply with OK."}],
            )
            text = next((block.text for block in response.content if getattr(block, "type", None) == "text"), "")
            usage = getattr(response, "usage", None)
            self._record_call(None, started, int(getattr(usage, "input_tokens", 0) or 0),
                              int(getattr(usage, "output_tokens", 0) or 0), "success", agent_name="health")
            self.last_error = None
            return {"ok": bool(text), "model": self.model, "response": text[:80]}
        except Exception as exc:
            self._record_call(None, started, 0, 0, "failed", agent_name="health")
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.error("Claude connection check failed: %s", self.last_error)
            return {"ok": False, "model": self.model, "error": self.last_error}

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
                self.last_error = "Anthropic API key is not configured; using deterministic fallback."
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError(self.last_error or "Anthropic client could not be initialized.")
            return self._mock_structured_output(prompt, response_model)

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
            images = load_prompt_images(image_path)
            if images:
                content = [
                    {"type": "image", "source": {"type": "base64", "media_type": media_type,
                        "data": base64.b64encode(image_bytes).decode("ascii")}}
                    for image_bytes, media_type in images
                ]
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
                    self._record_call(response_model, started, input_tokens, output_tokens, "success")
                    return result

            # If tool use was not triggered, attempt to parse JSON from text block
            for block in response.content:
                if hasattr(block, "text") and block.text:
                    parsed = json.loads(block.text)
                    result = response_model.model_validate(parsed)
                    self._record_call(response_model, started, input_tokens, output_tokens, "success")
                    return result

            raise RuntimeError("Claude did not return structured tool output.")

        except Exception as e:
            self._record_call(response_model, started, input_tokens, output_tokens, "failed")
            self.last_error = f"{type(e).__name__}: {e}"
            logger.warning("Live Claude call failed (%s).", e)
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError("The live language model request failed.") from e
            return self._mock_structured_output(prompt, response_model)

    def _record_call(self, response_model: type[BaseModel] | None, started: float,
                     input_tokens: int, output_tokens: int, outcome: str,
                     agent_name: str | None = None) -> None:
        latency_ms = int((time.perf_counter() - started) * 1000)
        agent = agent_name or ("content" if response_model and response_model.__name__ == "CaptionResult" else "commerce")
        cost = (input_tokens * settings.LLM_INPUT_COST_PER_MILLION +
                output_tokens * settings.LLM_OUTPUT_COST_PER_MILLION) / 1_000_000
        logger.info("llm_call tenant=%s agent=%s model=%s latency_ms=%d input_tokens=%d output_tokens=%d cost=%.8f outcome=%s",
                    current_tenant_id.get(), agent, self.model, latency_ms, input_tokens, output_tokens, cost, outcome)
        metrics_collector.observe_llm_call(
            model=self.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost=cost,
            status=outcome,
        )
        try:
            with SessionLocal() as db:
                db.add(LLMCallORM(tenant_id=current_tenant_id.get(), agent=agent, model=self.model,
                    latency_ms=latency_ms, input_tokens=input_tokens, output_tokens=output_tokens,
                    cost=cost, outcome=outcome))
                db.commit()
        except Exception:
            logger.debug("LLM telemetry persistence unavailable; structured log retained.")

    @staticmethod
    def _mock_structured_output(prompt: str, response_model: type[T]) -> T:
        """Deterministic mock generator for testing and standalone mode without API keys.

        Static because it derives everything from its arguments; GeminiClient reuses it.
        """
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

            if re.search(r"\b(bargain|discount|discounts|cheaper|lower\s+price|best\s+price|deal|deals)\b", c_lower) and not re.search(r"\bideal\b", c_lower):
                intent = "escalate_bargain"
            elif re.search(r"\b(bulk|wholesale|\d{2,}\s+(?:pieces|units))\b", c_lower):
                intent = "escalate_bulk"
            elif re.search(r"\b(custom|customized|customize|engrave|engraving|bespoke)\b", c_lower) and not re.search(r"\bcustomer\b", c_lower):
                intent = "escalate_custom"
            elif any(k in c_lower for k in ["refund", "return", "broken", "complaint", "damaged", "cancel"]):
                intent = "support"
            elif re.search(r"\b(yes|yeah|yep|sure|haan|confirm)\b", c_lower) or c_lower in ("ok", "yes"):
                intent = "confirm"
            elif re.search(r"\b(no|nope|nahi|not now|cancel)\b", c_lower):
                intent = "decline"
            elif re.search(r"\b(what\s+sizes?|which\s+sizes?|sizes?\s+available|kya\s+size|which\s+colou?rs?|what\s+material)\b", c_lower):
                intent = "variant_question"
            elif re.search(r"\b(under|below|less\s+than|budget|browse|options|for my sister|show me)\b", c_lower):
                intent = "browse"
            elif any(k in c_lower for k in ["place an order", "buy this", "i want to buy", "order this", "purchase", "take size", "i'll take", "take it in size"]):
                intent = "order"
            elif any(k in c_lower for k in ["shipping", "delivery", "deliver", "dispatch", "courier", "tracking"]):
                intent = "shipping"
            elif any(k in c_lower for k in ["price", "stock", "available", "material", "size", "product", "catalog", "ring", "necklace", "bracelet", "earring", "bangle", "pendant", "jewelry", "jewellery", "inr", "₹", "kitna hai"]):
                intent = "catalog"
            else:
                intent = "out_of_scope"
            quantity_match = re.search(r"\b(\d+)\s+(?:pieces?|items?|units?)\b", customer_text)
            quantity = max(1, min(10, int(quantity_match.group(1)))) if quantity_match else 1
            size_match = re.search(r"\bsize\s*([a-zA-Z0-9]+)\b", customer_text, re.IGNORECASE)
            size = size_match.group(1) if size_match else None
            return response_model.model_validate({"intent": intent, "quantity": quantity, "size": size, "confidence": 0.85})

        if response_model == AgentAction:
            # Analyze intent from keywords
            if any(k in lower_prompt for k in ["refund", "return", "broken", "angry", "manager", "complaint", "custom order", "bulk"]):
                return response_model.model_validate({
                    "agent": "commerce",
                    "intent": Intent.other,
                    "product_id": None,
                    "response_text": "I'm sorry this happened. I've flagged your message for seller review so the studio can follow up.",
                    "escalate": True,
                    "escalation_reason": "Customer requested refund, complaint, or bulk/custom inquiry.",
                    "confidence": 0.4,
                })
            elif any(k in lower_prompt for k in ["how much", "price", "cost", "discount", "bargain", "deal"]):
                escalate = any(k in lower_prompt for k in ["bargain", "discount", "cheaper", "lower price"])
                return response_model.model_validate({
                    "agent": "commerce",
                    "intent": Intent.price_query,
                    "product_id": None,
                    "response_text": "Our handcrafted pieces are priced based on ethically sourced stones and sterling silver craftsmanship! ✨",
                    "escalate": escalate,
                    "escalation_reason": "Customer attempting price negotiation or custom discount." if escalate else None,
                    "confidence": 0.85 if not escalate else 0.5,
                })
            elif any(k in lower_prompt for k in ["ship", "deliver", "tracking", "courier", "postage"]):
                return response_model.model_validate({
                    "agent": "commerce",
                    "intent": Intent.shipping_query,
                    "product_id": None,
                    "response_text": "I don't have live courier estimates or tracking connected yet. Share your order ID if you need help with an existing order.",
                    "escalate": False,
                    "escalation_reason": None,
                    "confidence": 0.95,
                })
            elif any(k in lower_prompt for k in ["available", "in stock", "stock", "left", "size"]):
                return response_model.model_validate({
                    "agent": "commerce",
                    "intent": Intent.stock_query,
                    "product_id": None,
                    "response_text": "Let me check that piece for you right away! ✨",
                    "escalate": False,
                    "escalation_reason": None,
                    "confidence": 0.9,
                })
            else:
                return response_model.model_validate({
                    "agent": "commerce",
                    "intent": Intent.other,
                    "product_id": None,
                    "response_text": f"Hello! Welcome to {tenant_setting('STORE_NAME') or 'our store'}. How can I help with your order today?",
                    "escalate": False,
                    "escalation_reason": None,
                    "confidence": 0.75,
                })

        elif response_model == CaptionResult:
            return response_model.model_validate({
                "caption": "Handcrafted with natural gemstones and intentional design. Each piece tells an earthy story. ✨🌿",
                "hashtags": ["#ProductSpotlight", "#D2C", "#ShopOnline"],
                "voice_match_notes": "Warm, earthy, artisanal tone with subtle sparkle emojis matching brand voice.",
            })

        # Generic default construct using model fields
        return response_model.model_construct()


# Gemini's response_schema accepts only a subset of JSON Schema. Pydantic emits keys it
# rejects outright - notably "title" on every model and field, plus "default" - raising
# "ValueError: Unknown field for Schema: title" and failing every structured call.
# Gemini rejects a deadline under ten seconds outright - 400 INVALID_ARGUMENT,
# "Manually set deadline 8s is too short", in about a tenth of a second. A
# too-eager timeout therefore does not shorten the wait, it removes the answer:
# every generation fails and only the fallback ever replies. The configured
# value is raised to this floor rather than passed through and rejected.
GEMINI_MIN_DEADLINE_SECONDS = 10


def gemini_deadline_ms() -> int:
    """The request deadline to send, never below what Gemini will accept."""
    return int(max(settings.GEMINI_TIMEOUT_SECONDS, GEMINI_MIN_DEADLINE_SECONDS) * 1000)


_GEMINI_SCHEMA_KEYS = frozenset({
    "type", "format", "description", "nullable", "enum",
    "items", "properties", "required", "maxItems", "minItems",
})


def to_gemini_schema(schema: dict[str, Any], defs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Reduce a Pydantic JSON Schema to the subset Gemini's response_schema accepts.

    Resolves $ref/$defs, collapses the Optional[X] anyOf pattern into `nullable`, and
    drops every key Gemini does not understand. Validation still happens afterwards
    against the Pydantic model, so narrowing the schema cannot loosen the contract.
    """
    if not isinstance(schema, dict):
        return schema
    if defs is None:
        defs = schema.get("$defs", {}) or {}

    if "$ref" in schema:
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        return to_gemini_schema(defs.get(name, {}), defs)

    if "anyOf" in schema:
        branches = [b for b in schema["anyOf"] if isinstance(b, dict) and b.get("type") != "null"]
        nullable = len(branches) != len(schema["anyOf"])
        converted: dict[str, Any] = to_gemini_schema(branches[0], defs) if branches else {"type": "string"}
        if nullable:
            converted["nullable"] = True
        if schema.get("description") and "description" not in converted:
            converted["description"] = schema["description"]
        return converted

    result: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in _GEMINI_SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            result[key] = {name: to_gemini_schema(sub, defs) for name, sub in value.items()}
        elif key == "items":
            result[key] = to_gemini_schema(value, defs)
        else:
            result[key] = value
    return result


class GeminiClient:
    """Wrapper around Google Gemini API supporting structured outputs via JSON mode."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self.api_key = api_key or settings.GEMINI_API_KEY
        self.model = model or settings.GEMINI_MODEL or "gemini-1.5-flash"
        self._client = None
        self.last_error: str | None = None

        if self.api_key:
            try:
                from google import genai
                from google.genai import types as genai_types
                # google-genai replaces the end-of-life google-generativeai package. The
                # client is model-agnostic, so the model name travels with each request.
                # A customer is waiting on every one of these calls, so cap the wait: the
                # SDK's default retry ladder kept a throttled model (HTTP 503) busy for
                # ~35 seconds before the deterministic fallback could answer at all.
                self._client = genai.Client(
                    api_key=self.api_key,
                    http_options=genai_types.HttpOptions(
                        timeout=gemini_deadline_ms(),
                        retry_options=genai_types.HttpRetryOptions(
                            attempts=settings.GEMINI_MAX_ATTEMPTS,
                        ),
                    ),
                )
            except ImportError:
                self.last_error = "The google-genai package is not installed."
                logger.warning("google-genai package not installed; live Gemini calls are unavailable.")

    @property
    def client_ready(self) -> bool:
        """Whether the Gemini SDK client was initialized with a configured key."""
        return self._client is not None

    @staticmethod
    def _token_counts(response: Any) -> tuple[int, int]:
        """Read prompt/candidate token counts from a response, tolerating absent usage."""
        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        # google-genai reports candidates_token_count; google-generativeai used the singular.
        candidate_tokens = int(
            getattr(usage, "candidates_token_count", None)
            or getattr(usage, "candidate_token_count", 0)
            or 0
        )
        return prompt_tokens, candidate_tokens

    def check_connection(self) -> dict[str, Any]:
        """Make a minimal live request so the seller can verify credentials/model access."""
        if self._client is None:
            if not self.last_error:
                self.last_error = "Gemini API key is not configured."
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError(self.last_error)
            return {"ok": False, "model": self.model, "error": self.last_error}
        started = time.perf_counter()
        try:
            response = self._client.models.generate_content(
                model=self.model,
                contents="Reply with OK.",
                config={"response_mime_type": "application/json"},
            )
            text = getattr(response, "text", "") or ""
            input_tokens, output_tokens = self._token_counts(response)
            self._record_call(None, started, input_tokens, output_tokens,
                              "success", agent_name="health")
            self.last_error = None
            return {"ok": bool(text), "model": self.model, "response": text[:80]}
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._record_call(None, started, 0, 0, "failed", agent_name="health")
            logger.error("Gemini connection check failed: %s", self.last_error)
            return {"ok": False, "model": self.model, "error": self.last_error}

    # The deterministic generator derives everything from its arguments, so both
    # providers share one implementation rather than drifting apart.
    _mock_structured_output = staticmethod(ClaudeClient._mock_structured_output)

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
                self.last_error = "Gemini API key is not configured; using deterministic fallback."
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError(self.last_error or "Gemini client could not be initialized.")
            return self._mock_structured_output(prompt, response_model)

        started = time.perf_counter()
        input_tokens = output_tokens = 0
        try:
            from google.genai import types

            # Build the response schema from the Pydantic model, narrowed to the subset
            # Gemini's response_schema accepts.
            tool_schema = to_gemini_schema(response_model.model_json_schema())

            config = types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=tool_schema,
            )
            if system_prompt:
                config.system_instruction = system_prompt

            # Images precede the prompt so the text can refer to them, matching Claude.
            parts: list[Any] = []
            for image_bytes, media_type in load_prompt_images(image_path):
                parts.append(types.Part.from_bytes(data=image_bytes, mime_type=media_type))
            parts.append(types.Part.from_text(text=prompt))

            response = self._client.models.generate_content(
                model=self.model,
                contents=[types.Content(role="user", parts=parts)],
                config=config,
            )
            input_tokens, output_tokens = self._token_counts(response)
            self.last_error = None

            # Extract JSON from response text
            response_text = getattr(response, "text", None) or "{}"
            try:
                parsed = json.loads(response_text)
                result = response_model.model_validate(parsed)
                self._record_call(response_model, started, input_tokens, output_tokens, "success")
                return result
            except json.JSONDecodeError:
                raise RuntimeError("Gemini did not return valid JSON output.")

        except Exception as e:
            self._record_call(response_model, started, input_tokens, output_tokens, "failed")
            self.last_error = f"{type(e).__name__}: {e}"
            logger.warning("Live Gemini call failed (%s).", e)
            if settings.APP_ENV == "production" or not settings.USE_MOCKS:
                raise LLMUnavailableError("The live language model request failed.") from e
            return self._mock_structured_output(prompt, response_model)

    def _record_call(self, response_model: type[BaseModel] | None, started: float,
                     input_tokens: int, output_tokens: int, outcome: str,
                     agent_name: str | None = None) -> None:
        latency_ms = int((time.perf_counter() - started) * 1000)
        agent = agent_name or ("content" if response_model and response_model.__name__ == "CaptionResult" else "commerce")
        cost = (input_tokens * settings.LLM_INPUT_COST_PER_MILLION +
                output_tokens * settings.LLM_OUTPUT_COST_PER_MILLION) / 1_000_000
        logger.info("llm_call tenant=%s agent=%s model=%s latency_ms=%d input_tokens=%d output_tokens=%d cost=%.8f outcome=%s",
                    current_tenant_id.get(), agent, self.model, latency_ms, input_tokens, output_tokens, cost, outcome)
        metrics_collector.observe_llm_call(
            model=self.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost=cost,
            status=outcome,
        )
        try:
            with SessionLocal() as db:
                db.add(LLMCallORM(tenant_id=current_tenant_id.get(), agent=agent, model=self.model,
                    latency_ms=latency_ms, input_tokens=input_tokens, output_tokens=output_tokens,
                    cost=cost, outcome=outcome))
                db.commit()
        except Exception:
            logger.debug("LLM telemetry persistence unavailable; structured log retained.")


# Default singleton instances.
# ClaudeClient is always constructed: it already degrades correctly on its own when no
# key is configured (deterministic mock in development, LLMUnavailableError in
# production). Assigning None here instead would break every caller that holds the
# singleton, including /llm/check and /llm/status.
claude_client = ClaudeClient()
gemini_client = GeminiClient()


def get_llm_client(model: str | None = None) -> ClaudeClient | GeminiClient:
    """Select a provider: Claude when keyed, else Gemini, else Claude's fail-closed path.

    `model` names a Claude model and is ignored for Gemini, which uses GEMINI_MODEL.
    Mirrors the precedence in agents/content/agent.py so every agent resolves alike.
    """
    if settings.ANTHROPIC_API_KEY:
        return ClaudeClient(model=model or settings.ANTHROPIC_MODEL)
    if settings.GEMINI_API_KEY:
        return GeminiClient(model=settings.GEMINI_MODEL)
    # No provider configured: ClaudeClient mocks in development and raises in production.
    return ClaudeClient(model=model or settings.ANTHROPIC_MODEL)
