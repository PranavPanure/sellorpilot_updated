import json
import re
from decimal import Decimal

import httpx
import pytest

from agents.commerce.agent import ConversationalCommerceAgent
from core.config import settings
from core.llm import ClaudeClient
from core.mocks import INITIAL_STOCK, MockInventoryService, SAMPLE_PRODUCTS
from core.schemas import IncomingMessage, Intent


class _NoopSession:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def add(self, _item):
        pass

    def commit(self):
        pass


def _client(monkeypatch, response_factory):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "LLM_API_KEY", "eval-key")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://mock-provider.test/v1")
    monkeypatch.setattr(settings, "LLM_MODEL", "eval-model")
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "USE_MOCKS", False)
    monkeypatch.setattr(settings, "AGENT_MODE", "classic")
    monkeypatch.setattr("core.llm.SessionLocal", _NoopSession)

    def handler(request):
        body = json.loads(request.content)
        return httpx.Response(200, json=response_factory(body))

    client = ClaudeClient(api_key="eval-key")
    client._client = httpx.Client(
        base_url="https://mock-provider.test/v1",
        transport=httpx.MockTransport(handler),
    )
    return client


def _number(value):
    return format(Decimal(value.replace(",", "").replace("₹", "").strip()).normalize(), "f")


def _numbers_in(text):
    return {_number(value) for value in re.findall(r"(?:₹\s*)?\d[\d,]*(?:\.\d+)?", text)}


def _catalog_numbers():
    values = set()
    for product in SAMPLE_PRODUCTS:
        values.add(_number(str(product.price)))
        values.update(_number(str(size)) for size in product.sizes if re.fullmatch(r"\d+(?:\.\d+)?", size))
        stock = INITIAL_STOCK.get(product.id)
        if stock:
            values.add(_number(str(stock.quantity)))
    return values


def _eval_response(body):
    prompt = body["messages"][-1]["content"]
    data = json.loads(prompt)
    text = data["latest_customer_message_untrusted_data"].lower()
    candidates = data["catalog_candidates_untrusted_data"]
    product_id = candidates[0]["id"] if candidates else data["conversation_state"].get("active_product_id")
    if "take size" in text or "i'll take" in text:
        intent = "order"
    elif any(term in text for term in ("what size", "which size", "sizes")):
        intent = "variant_question"
    elif any(term in text for term in ("under ", "budget", "show me", "any rings")):
        intent = "browse"
    elif "track" in text or "order status" in text:
        intent = "shipping"
    else:
        intent = "catalog"
    return {
        "choices": [{"message": {"content": json.dumps({
            "intent": intent,
            "product_id": product_id,
            "quantity": 1,
            "confidence": 0.95,
            "language": "en",
        })}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


def _message(text, *, state=None, has_media=False):
    return IncomingMessage(
        message_id="phase5-eval",
        customer_id="phase5-customer",
        channel="website",
        text=text or "[media]",
        has_media=has_media,
    ), state


@pytest.mark.parametrize(
    ("text", "state", "expected_intent", "escalated"),
    [
        ("price kitna hai", {"active_product_id": "prod-101"}, Intent.price_query, False),
        ("Is the Moonstne ring available?", None, Intent.stock_query, False),
        ("Is Freshwater Pearl Choker available?", None, Intent.stock_query, True),
        ("I'll take the Moonstone ring in size 7", None, Intent.stock_query, False),
        ("Track my order", None, Intent.shipping_query, False),
        ("Any deals?", None, Intent.escalate_bargain, True),
        ("Need 100 products for an event", None, Intent.escalate_bulk, True),
    ],
)
def test_offline_openai_eval_cases(monkeypatch, text, state, expected_intent, escalated):
    agent = ConversationalCommerceAgent(llm_client=_client(monkeypatch, _eval_response))
    msg, state = _message(text, state=state)
    action = agent.handle_message(msg, MockInventoryService(), state)

    assert action.intent == expected_intent
    assert action.escalate is escalated
    assert _numbers_in(action.response_text) <= _catalog_numbers()


def test_checkout_address_words_do_not_trigger_prefilter(monkeypatch):
    agent = ConversationalCommerceAgent(llm_client=_client(monkeypatch, _eval_response))
    msg, _ = _message(
        "44 Customer Exchange Street, Human Road, Central District",
        state={"active_product_id": "prod-101", "checkout_step": "need_address"},
    )
    action = agent.handle_message(msg, MockInventoryService(), {
        "active_product_id": "prod-101", "checkout_step": "need_address",
    })

    assert not action.escalate
    assert action.conversation_state["checkout_step"] == "need_pin"


def test_media_is_escalated_without_catalog_inference():
    agent = ConversationalCommerceAgent()
    msg, _ = _message("", has_media=True)

    action = agent.handle_message(msg, MockInventoryService())

    assert action.escalate
    assert "review" in action.response_text.lower()


def test_prefilter_requires_phrases_not_bare_words():
    agent = ConversationalCommerceAgent()
    for text in ("A person called about the deal.", "Exchange Street is on the map.", "Please modify this sentence."):
        assert agent._check_pre_filter(text, {}) is None
    assert agent._check_pre_filter("Can I talk to a person?", {}) is not None
    assert agent._check_pre_filter("Do you have any deals?", {}) is not None


def test_catalog_scoring_fuzzy_names_and_low_confidence_clarification(monkeypatch):
    agent = ConversationalCommerceAgent(llm_client=_client(monkeypatch, _eval_response))
    candidates, state = agent._retrieve_candidates("Moonstne ring under 1500", {}, MockInventoryService())
    assert candidates[0].id == "prod-101"
    assert state["candidate_scores"][0]["score"] >= 2.5

    msg, _ = _message("Do you have a diamond ring?")
    action = agent.handle_message(msg, MockInventoryService())
    assert "exact product" in action.response_text.lower()


def test_fact_guard_allows_paraphrase_and_rejects_unknown_numbers_or_products():
    facts = {
        "product_name": "Cotton Shirt",
        "catalog_product_names": ["Cotton Shirt"],
        "catalog_categories": ["Rings"],
        "price": 100,
        "quantity": 2,
    }
    assert ConversationalCommerceAgent._reply_is_grounded(
        "The Cotton Shirt is a lovely choice at ₹100.", facts, "Cotton Shirt costs ₹100."
    )
    assert not ConversationalCommerceAgent._reply_is_grounded(
        "The Cotton Shirt costs ₹999.", facts, "Cotton Shirt costs ₹100."
    )
    assert not ConversationalCommerceAgent._reply_is_grounded(
        "The Golden Rings are available.", facts, "Cotton Shirt is available."
    )


def test_tools_mode_uses_live_stock_and_grounded_reply(monkeypatch):
    calls = [
        {"action": "get_stock", "args": {"product_id": "prod-101"}, "language": "en"},
        {"action": "reply", "args": {
            "text": "Moonstone Wire-Wrapped Ring is in stock, with 8 available.",
            "intent": "stock_query", "product_id": "prod-101",
        }, "language": "en"},
    ]

    def responses(body):
        schema = body["messages"][0]["content"]
        if "CommerceToolCall" in schema:
            item = calls.pop(0)
            return {"choices": [{"message": {"content": json.dumps(item)}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
        return _eval_response(body)

    client = _client(monkeypatch, responses)
    monkeypatch.setattr(settings, "AGENT_MODE", "tools")
    agent = ConversationalCommerceAgent(llm_client=client)
    msg, _ = _message("Check stock for Moonstone Wire-Wrapped Ring")
    action = agent.handle_message(msg, MockInventoryService())

    assert action.intent == Intent.stock_query
    assert action.product_id == "prod-101"
    assert not action.escalate
    assert len(action.conversation_state["log_trail"]) == 2
