"""Offline contract checks for the live Claude request and commerce tool path."""

from datetime import datetime
from core.time import utcnow
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from agents.commerce.agent import ConversationalCommerceAgent
from core.config import Settings, settings
from core.llm import ClaudeClient, LLMUnavailableError
from core.mocks import MockInventoryService
from core.schemas import IncomingMessage, Intent, Product, StockStatus


class FakeMessages:
    def __init__(self, intent="catalog", product_id="prod-101", quantity=1):
        self.intent = intent
        self.product_id = product_id
        self.quantity = quantity
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if "tools" not in kwargs:
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="OK")])
        tool_name = kwargs["tools"][0]["name"]
        return SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="tool_use",
                    name=tool_name,
                    input={
                        "intent": self.intent,
                        "product_id": self.product_id,
                        "quantity": self.quantity,
                        "confidence": 0.98,
                    },
                )
            ]
        )


class FakeAnthropic:
    def __init__(self, messages):
        self.messages = messages


@pytest.fixture(autouse=True)
def use_anthropic_provider_for_contract_tests(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "anthropic")


def live_client(messages):
    client = ClaudeClient(api_key="test-key")
    client._client = FakeAnthropic(messages)
    return client


def message(text, context=None):
    return IncomingMessage(
        message_id="test",
        customer_id="guest",
        channel="instagram",
        text=text,
        timestamp=utcnow(),
        conversation_context=context,
    )


def test_live_commerce_uses_forced_structured_tool_and_inventory_facts():
    fake = FakeMessages(intent="catalog", product_id="prod-101")
    agent = ConversationalCommerceAgent(llm_client=live_client(fake))
    action = agent.handle_message(
        message("How much is the Moonstone ring?"), MockInventoryService()
    )
    call = fake.calls[0]
    assert call["tool_choice"]["type"] == "tool"
    assert action.product_id == "prod-101"
    assert "1,450" in action.response_text


def test_live_commerce_supports_a_non_jewelry_catalog_category():
    product = Product(
        id="home-1",
        name="Stoneware Planter",
        price=1200,
        category="Home & Garden",
        material="glazed ceramic",
        description="A planter for indoor use.",
    )
    inventory = MockInventoryService(
        products=[product],
        stock={
            "home-1": StockStatus(
                product_id="home-1",
                quantity=4,
                in_stock=True,
                low_stock=False,
                posted_on_instagram=False,
            )
        },
    )
    agent = ConversationalCommerceAgent(
        llm_client=live_client(FakeMessages(intent="catalog", product_id="home-1"))
    )
    action = agent.handle_message(message("How much is the Stoneware Planter?"), inventory)
    assert action.product_id == "home-1"
    assert "₹1,200" in action.response_text
    assert "glazed ceramic" in action.response_text


def test_live_commerce_declines_unrelated_question():
    agent = ConversationalCommerceAgent(llm_client=live_client(FakeMessages(intent="out_of_scope")))
    action = agent.handle_message(
        message("Can you write my physics homework?"), MockInventoryService()
    )
    assert action.intent == Intent.other
    assert "this store" in action.response_text


def test_unrelated_latest_question_does_not_inherit_product_candidates_from_history():
    fake = FakeMessages(intent="out_of_scope")
    agent = ConversationalCommerceAgent(llm_client=live_client(fake))
    action = agent.handle_message(
        message("Can you write my physics homework?", "customer: Moonstone Wire-Wrapped Ring"),
        MockInventoryService(),
    )
    prompt = fake.calls[0]["messages"][0]["content"]
    assert '"catalog_candidates_untrusted_data": []' in prompt
    assert action.intent == Intent.other


def test_clear_order_follow_up_can_resolve_product_from_history():
    fake = FakeMessages(intent="order", product_id="prod-101", quantity=1)
    agent = ConversationalCommerceAgent(llm_client=live_client(fake))
    action = agent.handle_message(
        message("Place the order", "customer: Moonstone Wire-Wrapped Ring"),
        MockInventoryService(),
    )
    prompt = fake.calls[0]["messages"][0]["content"]
    assert "Moonstone Wire-Wrapped Ring" in prompt
    assert action.intent == Intent.order_request
    assert action.product_id == "prod-101"


def test_invalid_model_product_id_is_not_replaced_with_first_candidate():
    fake = FakeMessages(intent="catalog", product_id="not-in-catalog")
    agent = ConversationalCommerceAgent(llm_client=live_client(fake))
    action = agent.handle_message(
        message("How much is the Moonstone ring?"), MockInventoryService()
    )
    assert action.intent == Intent.other
    assert action.product_id is None


def test_live_order_decision_carries_quantity_for_inventory_checked_checkout():
    fake = FakeMessages(intent="order", product_id="prod-101", quantity=2)
    agent = ConversationalCommerceAgent(llm_client=live_client(fake))
    action = agent.handle_message(
        message("Place the order", "customer: Moonstone Wire-Wrapped Ring"), MockInventoryService()
    )
    assert action.intent == Intent.order_request
    assert action.product_id == "prod-101"
    assert action.quantity == 2


def test_claude_connection_check_reports_a_real_response():
    fake = FakeMessages()
    result = live_client(fake).check_connection()
    assert result["ok"] is True
    assert result["response"] == "OK"


class SimpleOutput(BaseModel):
    answer: str


class FakeHTTPResponse:
    def __init__(self, payload, status_code=200, headers=None):
        self.payload = payload
        self.status_code = status_code
        self.headers = headers or {}

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "https://provider.test"),
                response=httpx.Response(self.status_code),
            )


class FakeOpenAIClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, path, json):
        self.calls.append((path, json))
        return self.responses.pop(0)


def use_openai_provider(monkeypatch, responses):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://provider.test/v1")
    monkeypatch.setattr(settings, "LLM_MODEL", "free-model")
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "USE_MOCKS", False)
    client = ClaudeClient(api_key="test-key", model="claude-sonnet-4-6")
    fake = FakeOpenAIClient(responses)
    client._client = fake
    return client, fake


def test_openai_config_selects_credential_and_requires_it_in_production():
    config = Settings(
        _env_file=None,
        APP_ENV="production",
        LLM_PROVIDER="openai",
        LLM_API_KEY="",
        ANTHROPIC_API_KEY="legacy-key",
    )
    assert config.llm_api_key == ""
    assert config.llm_model_name == "gpt-4o-mini"
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        config.validate_production()


def test_openai_client_uses_schema_json_mode_and_corrects_invalid_output(monkeypatch):
    client, fake = use_openai_provider(
        monkeypatch,
        [
            FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": '```json\n{"wrong": 1}\n```'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                }
            ),
            FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": 'prefix {"answer":"ok"} suffix'}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4},
                }
            ),
        ],
    )

    result = client.generate_structured_output(
        "Describe this",
        SimpleOutput,
        image_path="data:image/png;base64,AAAA",
    )

    assert result.answer == "ok"
    assert len(fake.calls) == 2
    path, first_payload = fake.calls[0]
    assert path == "/chat/completions"
    assert first_payload["model"] == "free-model"
    assert first_payload["temperature"] == 0.2
    assert first_payload["response_format"] == {"type": "json_object"}
    assert "JSON Schema" in first_payload["messages"][0]["content"]
    assert (
        first_payload["messages"][1]["content"][1]["image_url"]["url"]
        == "data:image/png;base64,AAAA"
    )
    assert "corrected JSON object" in fake.calls[1][1]["messages"][-1]["content"]


def test_openai_client_drops_unsupported_json_mode_on_bad_request(monkeypatch):
    client, fake = use_openai_provider(
        monkeypatch,
        [
            FakeHTTPResponse({}, status_code=400),
            FakeHTTPResponse({"choices": [{"message": {"content": '{"answer":"ok"}'}}]}),
        ],
    )

    assert client.generate_structured_output("prompt", SimpleOutput).answer == "ok"
    assert len(fake.calls) == 2
    assert "response_format" in fake.calls[0][1]
    assert "response_format" not in fake.calls[1][1]


def test_openai_client_caps_retry_after_and_fails_closed(monkeypatch):
    client, fake = use_openai_provider(
        monkeypatch,
        [
            FakeHTTPResponse({}, status_code=429, headers={"Retry-After": "99"}),
            FakeHTTPResponse({"choices": [{"message": {"content": "OK"}}]}),
        ],
    )
    monkeypatch.setattr(settings, "ANTHROPIC_MAX_RETRIES", 1)
    delays = []
    monkeypatch.setattr("core.llm.time.sleep", delays.append)

    assert client.check_connection()["ok"] is True
    assert delays == [8]
    assert len(fake.calls) == 2


def test_openai_connection_check_fails_closed(monkeypatch):
    client, _ = use_openai_provider(monkeypatch, [FakeHTTPResponse({}, status_code=401)])
    with pytest.raises(LLMUnavailableError):
        client.check_connection()


def test_openai_structured_output_raises_when_response_remains_invalid(monkeypatch):
    client, _ = use_openai_provider(
        monkeypatch,
        [
            FakeHTTPResponse({"choices": [{"message": {"content": '{"wrong":1}'}}]}),
            FakeHTTPResponse({"choices": [{"message": {"content": '{"still_wrong":1}'}}]}),
        ],
    )
    with pytest.raises(LLMUnavailableError):
        client.generate_structured_output("prompt", SimpleOutput)
