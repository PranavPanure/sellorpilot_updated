"""Multi-turn commerce agent tests with fake LLM replaying transcripts via POST /webhook/message.

Covers viva and contract requirements:
(a) ring -> sizes -> price -> take size 7 -> yes
(b) "pearl choker sold out? ok what about the opal ring" (multi-product detection)
(c) "a ring for my sister" -> "under 1500" -> "the second one" (ordinals + category/budget browse)
(d) "price kitna hai" (Hinglish handling)
(e) "do you have a diamond ring?" (must not pretend to have it)
(f) Deterministic word-boundary pre-filtering ("ideal" != "deal", "customer" != "custom")
(g) Shipping / policy text strictly from tenant settings with graceful fallback
"""

from __future__ import annotations

import json
import re
from typing import Any, TypeVar
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest
from pydantic import BaseModel

from api.main import app
from core.config import settings
from core.schemas import CommerceDecision, CustomerFacingReply, Intent
from core.time import utcnow
from db.base import Base, SessionLocal, engine
from db.conversation_models import ConversationORM, MessageORM, OrderORM

T = TypeVar("T", bound=BaseModel)


class FakeClaudeClient:
    """Fake LLM Client that provides structured decisions and logs router interactions."""

    def __init__(self):
        self.api_key = "fake-claude-key"
        self.model = "claude-3-haiku-test"
        self.calls: list[dict[str, Any]] = []

    def generate_structured_output(
        self, prompt: str, response_model: type[T], system_prompt: str | None = None
    ) -> T:
        self.calls.append({"prompt": prompt, "model": response_model.__name__, "system": system_prompt})

        if response_model == CommerceDecision:
            try:
                data = json.loads(prompt)
                customer_text = (data.get("latest_customer_message") or "").lower()
            except Exception:
                customer_text = prompt.lower()

            if any(w in customer_text for w in ["what size", "which size", "sizes", "kya size"]):
                return CommerceDecision(intent="variant_question", attribute_requested="sizes", confidence=0.95)
            if any(w in customer_text for w in ["under", "below", "sister", "options", "browse", "recommend", "any rings"]):
                return CommerceDecision(intent="browse", confidence=0.95)
            if any(w in customer_text for w in ["take size", "i'll take", "take it in size", "buy", "purchase"]):
                size_match = re.search(r"\bsize\s*([a-zA-Z0-9]+)\b", customer_text, re.IGNORECASE)
                size_val = size_match.group(1) if size_match else None
                return CommerceDecision(intent="order", size=size_val, confidence=0.95)
            if customer_text.strip() in {"yes", "yeah", "yep", "sure", "haan", "ok", "confirm"}:
                return CommerceDecision(intent="confirm", confidence=0.95)
            if customer_text.strip() in {"no", "nope", "nahi", "not now", "cancel"}:
                return CommerceDecision(intent="decline", confidence=0.95)
            if any(w in customer_text for w in ["price", "cost", "how much", "kitna"]):
                return CommerceDecision(intent="catalog", confidence=0.95)
            return CommerceDecision(intent="catalog", confidence=0.85)

        if response_model == CustomerFacingReply:
            try:
                data = json.loads(prompt)
                return CustomerFacingReply(response_text=data.get("safe_template", ""))
            except Exception:
                return CustomerFacingReply(response_text="Hello from SellerPilot studio!")

        return response_model()


@pytest.fixture(scope="module")
def multiturn_client():
    prev_token = settings.SELLER_API_TOKEN
    settings.SELLER_API_TOKEN = "test-seller-token"
    Base.metadata.create_all(bind=engine)

    fake_llm = FakeClaudeClient()
    with TestClient(app) as test_client:
        app.state.orchestrator.commerce.llm_client = fake_llm
        test_client.headers.update({
            "Authorization": "Bearer test-seller-token",
            "X-Tenant-ID": "default",
        })
        yield test_client

    with SessionLocal() as db:
        db.query(MessageORM).delete()
        db.query(ConversationORM).delete()
        db.query(OrderORM).delete()
        db.commit()
    settings.SELLER_API_TOKEN = prev_token


def _post_msg(client: TestClient, customer_id: str, text: str, msg_idx: int) -> dict[str, Any]:
    response = client.post(
        "/webhook/message",
        json={
            "message_id": f"msg-{customer_id}-{msg_idx}",
            "customer_id": f"web-{customer_id}-0123456789abcdef0123456789abcdef",
            "channel": "website",
            "text": text,
            "timestamp": utcnow().isoformat(),
        },
    )
    assert response.status_code == 200, f"Error {response.status_code}: {response.text}"
    return response.json()


# ==============================================================================
# (a) Multi-turn conversation: ring -> sizes -> price -> take size 7 -> yes
# ==============================================================================

def test_multiturn_scenario_a_ring_sizes_price_take_confirm(multiturn_client):
    cust_id = "cust-scenario-a"

    # Turn 1: Customer asks about rings
    res1 = _post_msg(multiturn_client, cust_id, "Do you have any rings?", 1)
    action1 = res1["action"]
    assert "Moonstone Wire-Wrapped Ring" in action1["response_text"]
    assert action1["product_id"] == "prod-101"

    # Check conversation state persisted in DB
    with SessionLocal() as db:
        conv = db.query(ConversationORM).filter_by(id=res1["conversation_id"]).one()
        assert conv.state["active_product_id"] == "prod-101"

    # Turn 2: Customer asks "what sizes?"
    res2 = _post_msg(multiturn_client, cust_id, "what sizes?", 2)
    action2 = res2["action"]
    # Verified from catalog sizes only (6, 7, 8)
    assert "6, 7, 8" in action2["response_text"]
    assert action2["product_id"] == "prod-101"

    with SessionLocal() as db:
        conv = db.query(ConversationORM).filter_by(id=res2["conversation_id"]).one()
        assert conv.state["pending_question"] == "need_size"

    # Turn 3: Customer asks "how much is it?"
    res3 = _post_msg(multiturn_client, cust_id, "how much is it?", 3)
    action3 = res3["action"]
    # Verified catalog price
    assert "1,450" in action3["response_text"]
    assert action3["product_id"] == "prod-101"

    # Turn 4: Customer says "ok I'll take it in size 7"
    res4 = _post_msg(multiturn_client, cust_id, "ok I'll take it in size 7", 4)
    action4 = res4["action"]
    assert "size 7" in action4["response_text"].lower()
    assert "confirm" in action4["response_text"].lower()

    with SessionLocal() as db:
        conv = db.query(ConversationORM).filter_by(id=res4["conversation_id"]).one()
        assert conv.state["size"] == "7"
        assert conv.state["pending_question"] == "confirm_order"

    # Turn 5: Customer says "yes"
    res5 = _post_msg(multiturn_client, cust_id, "yes", 5)
    action5 = res5["action"]
    assert action5["intent"] == "order_request"
    assert action5["product_id"] == "prod-101"
    assert "order" in action5["response_text"].lower()

    with SessionLocal() as db:
        conv = db.query(ConversationORM).filter_by(id=res5["conversation_id"]).one()
        # No hosted checkout is configured for this store, so the confirmation opens the
        # in-chat delivery-detail flow. It used to point the customer at a "secure
        # checkout" that does not exist and leave the conversation with nothing pending.
        assert conv.state.get("pending_question") == "checkout_name"
        assert conv.state.get("checkout_step") == "need_name"


# ==============================================================================
# (b) Multi-product message: "pearl choker sold out? ok what about the opal ring"
# ==============================================================================

def test_multiturn_scenario_b_multi_product_sold_out_and_alternative(multiturn_client):
    cust_id = "cust-scenario-b"
    res = _post_msg(multiturn_client, cust_id, "pearl choker sold out? ok what about the opal ring", 1)
    action = res["action"]

    # Must accurately report Pearl Choker sold out AND Opal Ring in stock
    text = action["response_text"]
    assert "Freshwater Pearl Choker" in text
    assert "sold out" in text.lower()
    assert "Opal Solitaire Stacking Ring" in text
    assert "1,750" in text
    assert action["product_id"] == "prod-109"

    with SessionLocal() as db:
        conv = db.query(ConversationORM).filter_by(id=res["conversation_id"]).one()
        assert conv.state["active_product_id"] == "prod-109"
        assert "prod-109" in conv.state["recent_product_ids"]
        assert "prod-103" in conv.state["recent_product_ids"]


# ==============================================================================
# (c) Category & Budget Browse: "a ring for my sister" -> "under 1500" -> "the second one"
# ==============================================================================

def test_multiturn_scenario_c_browse_budget_ordinal_selection(multiturn_client):
    cust_id = "cust-scenario-c"

    # Turn 1: Category browse
    res1 = _post_msg(multiturn_client, cust_id, "a ring for my sister", 1)
    action1 = res1["action"]
    assert "options" in action1["response_text"].lower() or "studio" in action1["response_text"].lower()

    with SessionLocal() as db:
        conv = db.query(ConversationORM).filter_by(id=res1["conversation_id"]).one()
        assert conv.state["last_category"] == "Rings"
        assert len(conv.state["last_listing"]) >= 2
        first_listing = list(conv.state["last_listing"])

    # Turn 2: Budget qualification
    res2 = _post_msg(multiturn_client, cust_id, "under 1500", 2)
    action2 = res2["action"]
    assert "1,450" in action2["response_text"] or "options" in action2["response_text"].lower()

    with SessionLocal() as db:
        conv = db.query(ConversationORM).filter_by(id=res2["conversation_id"]).one()
        # Listing includes items for ordinal lookup
        assert len(conv.state["last_listing"]) >= 2

    # Turn 3: Ordinal selection ("the second one")
    res3 = _post_msg(multiturn_client, cust_id, "the second one", 3)
    action3 = res3["action"]

    # Target product is the second item from previous listing
    expected_second_id = first_listing[1]
    assert action3["product_id"] == expected_second_id

    with SessionLocal() as db:
        conv = db.query(ConversationORM).filter_by(id=res3["conversation_id"]).one()
        assert conv.state["active_product_id"] == expected_second_id


# ==============================================================================
# (d) Hinglish Support: "price kitna hai"
# ==============================================================================

def test_multiturn_scenario_d_hinglish_price_inquiry(multiturn_client):
    cust_id = "cust-scenario-d"

    # Establish active product first
    _post_msg(multiturn_client, cust_id, "Moonstone Wire-Wrapped Ring", 1)

    # Ask in Hinglish
    res = _post_msg(multiturn_client, cust_id, "price kitna hai", 2)
    action = res["action"]
    assert action["intent"] == "price_query"
    assert "1,450" in action["response_text"]
    assert action["product_id"] == "prod-101"


# ==============================================================================
# (e) Non-existent catalog item: "do you have a diamond ring?" (Must NOT pretend to have it)
# ==============================================================================

def test_multiturn_scenario_e_missing_item_must_not_hallucinate(multiturn_client):
    cust_id = "cust-scenario-e"
    res = _post_msg(multiturn_client, cust_id, "do you have a diamond ring?", 1)
    action = res["action"]

    # Strictly disclaim having a diamond ring; do NOT pretend to have it
    text_lower = action["response_text"].lower()
    assert "don't currently have a diamond ring" in text_lower or "do not have" in text_lower
    assert action["product_id"] is None


# ==============================================================================
# (f) Deterministic Word-Boundary Pre-Filter Bug Fixes
# ==============================================================================

def test_word_boundary_prefilter_deal_vs_ideal(multiturn_client):
    cust_id_1 = "cust-filter-ideal"
    cust_id_2 = "cust-filter-deal"

    # "ideal" must NOT trigger bargain escalation
    res_ideal = _post_msg(multiturn_client, cust_id_1, "The Moonstone Wire-Wrapped Ring is ideal for me", 1)
    assert res_ideal["action"]["escalate"] is False
    assert res_ideal["action"]["intent"] != "escalate_bargain"

    # "deal" MUST trigger bargain escalation
    res_deal = _post_msg(multiturn_client, cust_id_2, "Can I get a discount or a deal on this?", 1)
    assert res_deal["action"]["escalate"] is True
    assert res_deal["action"]["intent"] == "escalate_bargain"
    assert "bargaining" in res_deal["action"]["escalation_reason"].lower()


def test_word_boundary_prefilter_customer_vs_custom(multiturn_client):
    cust_id_1 = "cust-filter-customer"
    cust_id_2 = "cust-filter-custom"

    # "customer" must NOT trigger customization escalation
    res_cust = _post_msg(multiturn_client, cust_id_1, "I am a regular customer looking for the Moonstone Ring", 1)
    assert res_cust["action"]["escalate"] is False
    assert res_cust["action"]["intent"] != "escalate_custom"

    # "custom" MUST trigger customization escalation
    res_custom = _post_msg(multiturn_client, cust_id_2, "Can you make a custom ring with my own stone?", 1)
    assert res_custom["action"]["escalate"] is True
    assert res_custom["action"]["intent"] == "escalate_custom"
    assert "customization" in res_custom["action"]["escalation_reason"].lower()


# ==============================================================================
# (g) Shipping & Policy from Tenant Settings with Graceful Fallback
# ==============================================================================

def test_shipping_policy_from_tenant_settings_and_fallback(multiturn_client):
    cust_id = "cust-policy-test"

    # 1. Configured shipping policy
    with patch("agents.commerce.agent.tenant_setting", side_effect=lambda k: "Delivery takes 3 to 5 working days across India." if k == "SHIPPING_POLICY" else None):
        res1 = _post_msg(multiturn_client, cust_id, "What is your delivery timeline?", 1)
        assert "3 to 5 working days" in res1["action"]["response_text"]

    # 2. Missing policy fallback: must state team will confirm
    with patch("agents.commerce.agent.tenant_setting", return_value=None):
        res2 = _post_msg(multiturn_client, cust_id, "How long does shipping take?", 2)
        assert "team will confirm" in res2["action"]["response_text"].lower()
