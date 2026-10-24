"""Offline contract checks for the live Claude request and commerce tool path."""
from datetime import datetime
from core.time import utcnow
from types import SimpleNamespace

from agents.commerce.agent import ConversationalCommerceAgent
from core.llm import ClaudeClient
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
        return SimpleNamespace(content=[SimpleNamespace(
            type="tool_use", name=tool_name,
            input={"intent": self.intent, "product_id": self.product_id,
                   "quantity": self.quantity, "confidence": 0.98},
        )])


class FakeAnthropic:
    def __init__(self, messages):
        self.messages = messages


def live_client(messages):
    client = ClaudeClient(api_key="test-key")
    client._client = FakeAnthropic(messages)
    return client


def message(text, context=None):
    return IncomingMessage(message_id="test", customer_id="guest", channel="instagram",
                           text=text, timestamp=utcnow(), conversation_context=context)


def test_live_commerce_uses_forced_structured_tool_and_inventory_facts():
    fake = FakeMessages(intent="catalog", product_id="prod-101")
    agent = ConversationalCommerceAgent(llm_client=live_client(fake))
    action = agent.handle_message(message("How much is the Moonstone ring?"), MockInventoryService())
    call = fake.calls[0]
    assert call["tool_choice"]["type"] == "tool"
    assert action.product_id == "prod-101"
    assert "1,450" in action.response_text


def test_live_commerce_supports_a_non_jewelry_catalog_category():
    product = Product(
        id="home-1", name="Stoneware Planter", price=1200,
        category="Home & Garden", material="glazed ceramic",
        description="A planter for indoor use.",
    )
    inventory = MockInventoryService(
        products=[product],
        stock={"home-1": StockStatus(
            product_id="home-1", quantity=4, in_stock=True,
            low_stock=False, posted_on_instagram=False,
        )},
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
    action = agent.handle_message(message("Can you write my physics homework?"), MockInventoryService())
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
    action = agent.handle_message(message("How much is the Moonstone ring?"), MockInventoryService())
    assert action.intent == Intent.other
    assert action.product_id is None


def test_live_order_decision_carries_quantity_for_inventory_checked_checkout():
    fake = FakeMessages(intent="order", product_id="prod-101", quantity=2)
    agent = ConversationalCommerceAgent(llm_client=live_client(fake))
    action = agent.handle_message(message("Place the order", "customer: Moonstone Wire-Wrapped Ring"), MockInventoryService())
    assert action.intent == Intent.order_request
    assert action.product_id == "prod-101"
    assert action.quantity == 2


def test_claude_connection_check_reports_a_real_response():
    fake = FakeMessages()
    result = live_client(fake).check_connection()
    assert result["ok"] is True
    assert result["response"] == "OK"
