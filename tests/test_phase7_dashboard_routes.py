"""Seller inbox API branches tested directly against isolated database sessions."""
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.config import settings
from core.time import utcnow
from db.base import Base
from db.conversation_models import ConversationORM, MessageORM
from db.tenant_scope import current_tenant_id


@pytest.fixture
def inbox_db(monkeypatch):
    import db.agent_models  # noqa: F401
    import db.conversation_models  # noqa: F401
    import db.inventory_models  # noqa: F401
    monkeypatch.setattr(settings, "APP_ENV", "development")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    token = current_tenant_id.set("default")
    db = Session(engine)
    try:
        yield db
    finally:
        db.close()
        current_tenant_id.reset(token)
        engine.dispose()


def test_conversation_inbox_attention_assignment_history_and_website_session(inbox_db):
    from api.routes_chat import (AttentionUpdatePayload, get_conversation_history,
        get_website_chat_session, list_attention_queue, list_conversations, update_attention)
    session_id = "web-" + "q" * 32
    conversation = ConversationORM(customer_id=session_id, channel="website")
    inbox_db.add(conversation)
    inbox_db.flush()
    inbox_db.add_all([
        MessageORM(conversation_id=conversation.id, message_id="customer-message", sender="customer",
                   text="Can you help?", timestamp=utcnow()),
        MessageORM(conversation_id=conversation.id, message_id="agent-message", sender="agent",
                   text="I flagged this for review.", escalated=True, escalation_reason="Needs seller",
                   delivery_status="failed", timestamp=utcnow()),
    ])
    inbox_db.commit()
    conversations = list_conversations(customer_id=session_id, channel="website", limit=50,
                                       offset=0, _seller=None, db=inbox_db)
    assert conversations[0]["message_count"] == 2
    assert conversations[0]["needs_attention"] and conversations[0]["delivery_failed"]
    queue = list_attention_queue(limit=50, offset=0, _seller=None, db=inbox_db)
    assert queue[0]["reason"] == "Needs seller"
    assigned = update_attention(conversation.id, AttentionUpdatePayload(assigned_to="  seller@example.test "), None, inbox_db)
    assert assigned["assigned_to"] == "seller@example.test"
    resolved = update_attention(conversation.id, AttentionUpdatePayload(resolved=True), None, inbox_db)
    assert resolved["resolved"] is True
    reopened = update_attention(conversation.id, AttentionUpdatePayload(resolved=False), None, inbox_db)
    assert reopened["resolved"] is False
    history = get_conversation_history(conversation.id, None, inbox_db)
    assert [message["sender"] for message in history["messages"]] == ["customer", "agent"]
    session = get_website_chat_session(session_id, inbox_db)
    assert len(session["messages"]) == 2
    with pytest.raises(HTTPException) as invalid_session:
        get_website_chat_session("web-short", inbox_db)
    assert invalid_session.value.status_code == 404
    assert get_website_chat_session("web-" + "z" * 32, inbox_db) == {"messages": []}


def test_inbox_reply_retry_and_missing_conversation_paths(inbox_db, monkeypatch):
    from api.routes_chat import (SellerReplyPayload, get_conversation_history, retry_message_delivery,
                                 send_seller_reply, update_attention)
    from core.meta import MetaProviderError

    with pytest.raises(HTTPException) as missing:
        get_conversation_history(9000, None, inbox_db)
    assert missing.value.status_code == 404
    with pytest.raises(HTTPException) as missing:
        update_attention(9000, __import__("api.routes_chat", fromlist=["AttentionUpdatePayload"]).AttentionUpdatePayload(), None, inbox_db)
    assert missing.value.status_code == 404
    conversation = ConversationORM(customer_id="ig-customer", channel="instagram")
    inbox_db.add(conversation)
    inbox_db.flush()
    reply = MessageORM(conversation_id=conversation.id, message_id="reply-failed", sender="agent",
        text="A reply", delivery_status="failed", delivery_error="MetaProviderError")
    inbox_db.add(reply)
    inbox_db.commit()
    monkeypatch.setattr("api.routes_chat._send_channel_reply", lambda *args: {"messages": [{"id": "provider-id"}]})
    assert retry_message_delivery(conversation.id, reply.message_id, None, inbox_db)["status"] == "sent"
    assert send_seller_reply(conversation.id, SellerReplyPayload(text="A human response"), None, inbox_db)["status"] == "sent"
    with pytest.raises(HTTPException) as conflict:
        retry_message_delivery(conversation.id, reply.message_id, None, inbox_db)
    assert conflict.value.status_code == 409
    monkeypatch.setattr("api.routes_chat._send_channel_reply", lambda *args: (_ for _ in ()).throw(MetaProviderError("offline")))
    with pytest.raises(HTTPException) as error:
        send_seller_reply(conversation.id, SellerReplyPayload(text="A second reply"), None, inbox_db)
    assert error.value.status_code == 502
