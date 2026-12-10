"""Regression tests for conversations that got stuck in the chat checkout.

A Telegram thread reached the PIN-code step and never left it: every later message -
greetings, "lets start over", a fresh product question, even /start - was answered with
"Please provide a valid 6-digit Indian PIN code." These tests pin the ways out.
"""

import pytest

from agents.commerce.agent import ConversationalCommerceAgent
from core.mocks import MockInventoryService
from core.schemas import AgentAction, IncomingMessage, Intent
from core.time import utcnow

CHECKOUT_FIELDS = (
    "checkout_step", "checkout_name", "checkout_phone", "checkout_address", "checkout_pin",
)


@pytest.fixture
def agent():
    return ConversationalCommerceAgent()


@pytest.fixture
def inventory():
    return MockInventoryService()


def _awaiting_pin() -> dict:
    return {
        "active_product_id": "prod-101",
        "checkout_step": "need_pin",
        "pending_question": "checkout_pin",
        "checkout_name": "Priya Sharma",
        "checkout_phone": "9876543210",
        "checkout_address": "203, Chintamani Nagar, Pune",
        "quantity": 1,
    }


def _say(agent, inventory, text: str, state: dict) -> AgentAction:
    msg = IncomingMessage(
        message_id=f"msg-{abs(hash(text)) % 10000}",
        customer_id="cust-stuck",
        channel="telegram",
        text=text,
        timestamp=utcnow(),
    )
    return agent.handle_message(msg, inventory, state)


@pytest.mark.parametrize(
    "exit_text",
    ["cancel", "no i wont", "Lets start over", "/start", "stop this", "never mind", "rehne do"],
)
def test_customer_can_leave_checkout_in_their_own_words(agent, inventory, exit_text):
    action = _say(agent, inventory, exit_text, _awaiting_pin())

    assert "pin code" not in action.response_text.lower()
    assert all(not action.conversation_state.get(field) for field in CHECKOUT_FIELDS)


def test_second_unusable_reply_names_the_way_out(agent, inventory):
    state = _awaiting_pin()
    first = _say(agent, inventory, "what?", state)
    second = _say(agent, inventory, "huh", first.conversation_state)

    assert "pin code" in first.response_text.lower()
    assert "cancel" not in first.response_text.lower()
    assert "cancel" in second.response_text.lower()


def test_checkout_gives_up_instead_of_repeating_itself(agent, inventory):
    state = _awaiting_pin()
    for text in ("what?", "huh"):
        state = _say(agent, inventory, text, state).conversation_state

    final = _say(agent, inventory, "i dont understand", state)

    assert final.escalate is True
    assert "need_pin" in (final.escalation_reason or "")
    assert all(not final.conversation_state.get(field) for field in CHECKOUT_FIELDS)

    # The conversation is usable again straight afterwards.
    after = _say(agent, inventory, "Do you have any rings?", final.conversation_state)
    assert "pin code" not in after.response_text.lower()


def test_asking_for_a_person_stops_the_checkout_prompts(agent, inventory):
    action = _say(agent, inventory, "I want to talk to a person", _awaiting_pin())

    assert action.escalate is True
    assert all(not action.conversation_state.get(field) for field in CHECKOUT_FIELDS)

    follow_up = _say(agent, inventory, "Hello", action.conversation_state)
    assert "pin code" not in follow_up.response_text.lower()


def test_completed_checkout_is_unaffected(agent, inventory):
    state = {
        "active_product_id": "prod-101",
        "checkout_step": "need_name",
        "pending_question": "checkout_name",
        "quantity": 1,
    }
    for text in ("Priya Sharma", "9876543210", "203, Chintamani Nagar, Pune"):
        state = _say(agent, inventory, text, state).conversation_state

    final = _say(agent, inventory, "411036", state)
    assert final.intent == Intent.order_request
    assert final.product_id == "prod-101"


def test_a_bare_greeting_is_not_answered_with_a_product_pitch(agent, inventory):
    state = {"active_product_id": "prod-101", "quantity": 1}
    for greeting in ("Hi", "Hello", "hey there", "Namaste"):
        action = _say(agent, inventory, greeting, dict(state))
        reply = action.response_text.lower()
        assert "in stock" not in reply
        assert "place an order" in reply or "what are you looking for" in reply


def test_an_unknown_item_is_not_answered_with_the_active_product(agent, inventory):
    state = {"active_product_id": "prod-101", "quantity": 1}
    action = _say(agent, inventory, "Are nike shoes available?", state)

    assert action.product_id is None
    assert "don't currently have nike shoes" in action.response_text.lower()
    assert "moonstone" not in action.response_text.lower()


def test_a_follow_up_about_the_active_product_still_works(agent, inventory):
    state = {"active_product_id": "prod-101", "quantity": 1}
    action = _say(agent, inventory, "Do you have this in size 7?", state)

    assert "don't currently have" not in action.response_text.lower()
