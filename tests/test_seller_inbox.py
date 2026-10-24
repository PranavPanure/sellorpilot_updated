"""Tests for seller inbox for escalations:
- Queue with reasons and multiple escalation aggregations
- Assign and reassign to team members
- "Take over" mode that pauses the bot for that conversation
- Resume bot mode allowing automated replies again
- Internal notes (team-only, never exposed in customer chat)
- Canned replies (CRUD, shortcut collision handling, reply via canned_reply_id)
- SLA timers (active, warning, breached, resolved, not_escalated)
- Seller notifications (email via SMTP and WhatsApp via Meta Cloud)
- Meta 24-hour messaging window enforcement (open within 24h, blocked after 24h)
- Strict tenant scoping and isolation across all features
"""

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from api.routes_chat import (
    AttentionUpdatePayload,
    CannedReplyCreatePayload,
    CannedReplyUpdatePayload,
    InternalNotePayload,
    SellerReplyPayload,
    add_internal_note,
    compute_conversation_sla,
    compute_meta_messaging_window,
    create_canned_reply,
    delete_canned_reply,
    get_conversation_history,
    list_attention_queue,
    list_canned_replies,
    list_internal_notes,
    process_incoming_message,
    resume_bot_conversation,
    send_seller_reply,
    takeover_conversation,
    update_attention,
    update_canned_reply,
)
from core.config import settings
from core.notifications import notify_new_escalation, send_seller_notification
from core.schemas import AgentAction, IncomingMessage, Intent
from core.time import utcnow
from db.base import Base
from db.conversation_models import (
    CannedReplyORM,
    ConversationNoteORM,
    ConversationORM,
    MessageORM,
)
from db.pii import customer_lookup_hash
from db.tenant_scope import current_tenant_id


@pytest.fixture
def inbox_db(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "development")
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    token = current_tenant_id.set("test-seller-tenant")
    db = Session(engine)
    try:
        yield db
    finally:
        db.close()
        current_tenant_id.reset(token)
        engine.dispose()


def test_attention_queue_with_reasons(inbox_db):
    """Attention queue aggregates reasons, tracks SLA, bot status, and notes count."""
    conv1 = ConversationORM(
        customer_id="cust-101",
        channel="instagram",
        escalation_reason="Human review requested by safety rule.",
        escalated_at=utcnow() - timedelta(minutes=5),
        created_at=utcnow() - timedelta(minutes=10),
        updated_at=utcnow() - timedelta(minutes=5),
    )
    conv2 = ConversationORM(
        customer_id="cust-102",
        channel="whatsapp",
        escalated_at=utcnow() - timedelta(minutes=2),
        created_at=utcnow() - timedelta(minutes=5),
        updated_at=utcnow() - timedelta(minutes=2),
    )
    conv_resolved = ConversationORM(
        customer_id="cust-103",
        channel="website",
        escalated_at=utcnow() - timedelta(minutes=20),
        resolved_at=utcnow() - timedelta(minutes=1),
        created_at=utcnow() - timedelta(minutes=25),
        updated_at=utcnow() - timedelta(minutes=1),
    )
    inbox_db.add_all([conv1, conv2, conv_resolved])
    inbox_db.flush()

    # Add messages to conv2 with distinct escalation reasons
    inbox_db.add_all([
        MessageORM(
            conversation_id=conv2.id,
            message_id="m1",
            sender="customer",
            text="Can I get 50% discount?",
            timestamp=utcnow() - timedelta(minutes=4),
        ),
        MessageORM(
            conversation_id=conv2.id,
            message_id="m2",
            sender="agent",
            text="I need seller confirmation.",
            escalated=True,
            escalation_reason="Bargaining request exceeding threshold",
            timestamp=utcnow() - timedelta(minutes=3),
        ),
        MessageORM(
            conversation_id=conv2.id,
            message_id="m3",
            sender="agent",
            text="Also checking bulk availability.",
            escalated=True,
            escalation_reason="Bulk inquiry > 50 units",
            timestamp=utcnow() - timedelta(minutes=2),
        ),
    ])
    # Add a note to conv1
    inbox_db.add(ConversationNoteORM(
        conversation_id=conv1.id,
        author="agent_alice",
        text="Customer called about delivery issue",
        created_at=utcnow(),
    ))
    inbox_db.commit()

    queue = list_attention_queue(limit=50, offset=0, _seller=None, db=inbox_db)

    # Resolved conversation should NOT appear in queue
    assert len(queue) == 2
    ids = [q["conversation_id"] for q in queue]
    assert conv_resolved.id not in ids
    assert conv1.id in ids
    assert conv2.id in ids

    # Find conv2 in queue
    q2 = next(q for q in queue if q["conversation_id"] == conv2.id)
    assert len(q2["reasons"]) == 2
    assert "Bargaining request exceeding threshold" in q2["reasons"]
    assert "Bulk inquiry > 50 units" in q2["reasons"]
    assert q2["channel"] == "whatsapp"
    assert q2["sla"]["status"] in ("active", "warning")
    assert q2["meta_window"]["can_reply"] is True
    assert q2["notes_count"] == 0

    # Find conv1 in queue
    q1 = next(q for q in queue if q["conversation_id"] == conv1.id)
    assert q1["notes_count"] == 1
    assert "Human review requested by safety rule." in q1["reasons"]


def test_assign_team_member_and_resolve(inbox_db):
    """Team members can be assigned, reassigned, and unassigned; resolving clears queue."""
    conv = ConversationORM(
        customer_id="cust-201",
        channel="whatsapp",
        escalated_at=utcnow(),
    )
    inbox_db.add(conv)
    inbox_db.commit()

    # Initial assign
    res1 = update_attention(conv.id, AttentionUpdatePayload(assigned_to="alice@store.com"), None, inbox_db)
    assert res1["assigned_to"] == "alice@store.com"
    inbox_db.refresh(conv)
    assert conv.assigned_to == "alice@store.com"

    # Reassign
    res2 = update_attention(conv.id, AttentionUpdatePayload(assigned_to="bob@store.com"), None, inbox_db)
    assert res2["assigned_to"] == "bob@store.com"
    inbox_db.refresh(conv)
    assert conv.assigned_to == "bob@store.com"

    # Unassign
    res3 = update_attention(conv.id, AttentionUpdatePayload(assigned_to=""), None, inbox_db)
    assert res3["assigned_to"] is None

    # Resolve
    res4 = update_attention(conv.id, AttentionUpdatePayload(resolved=True), None, inbox_db)
    assert res4["resolved"] is True
    inbox_db.refresh(conv)
    assert conv.resolved_at is not None

    # Queue is now empty
    queue = list_attention_queue(limit=50, offset=0, _seller=None, db=inbox_db)
    assert len(queue) == 0


def test_takeover_mode_pauses_bot(inbox_db):
    """Take over mode pauses bot: customer messages are recorded, bot replies are suppressed."""
    cust_id = "web-" + "3" * 32
    conv = ConversationORM(
        customer_id=cust_id,
        customer_id_hash=customer_lookup_hash(cust_id, "test-seller-tenant"),
        channel="website",
        escalated_at=utcnow(),
    )
    inbox_db.add(conv)
    inbox_db.commit()

    # Seller triggers takeover
    seller_info = {"user_id": "seller_sarah", "role": "seller"}
    takeover_res = takeover_conversation(conv.id, seller=seller_info, db=inbox_db)
    assert takeover_res["bot_paused"] is True
    assert takeover_res["bot_paused_by"] == "seller_sarah"
    assert takeover_res["status"] == "takeover_active"

    inbox_db.refresh(conv)
    assert conv.bot_paused is True
    assert conv.bot_paused_at is not None

    mock_request = MagicMock()
    mock_request.url.path = "/chat/message"
    mock_orchestrator = MagicMock()
    mock_request.app.state.orchestrator = mock_orchestrator

    inbound = IncomingMessage(
        customer_id=cust_id,
        channel="website",
        text="Hello, are you there?",
        message_id="msg-cust-takeover-1",
        timestamp=utcnow(),
    )

    result = process_incoming_message(inbound, mock_request, inbox_db)

    assert result["status"] == "bot_paused"
    assert result["reply_message_id"] is None
    assert result["action"] is None
    assert mock_orchestrator.process_event.call_count == 0

    # Verify message was saved to database
    saved_msg = inbox_db.query(MessageORM).filter_by(sender="customer").first()
    assert saved_msg is not None
    assert saved_msg.text == "Hello, are you there?"


def test_resume_bot_mode(inbox_db):
    """Resuming bot re-enables automated AI responses."""
    cust_id = "web-" + "4" * 32
    conv = ConversationORM(
        customer_id=cust_id,
        customer_id_hash=customer_lookup_hash(cust_id, "test-seller-tenant"),
        channel="website",
        bot_paused=True,
        bot_paused_at=utcnow() - timedelta(minutes=10),
        bot_paused_by="seller_sarah",
    )
    inbox_db.add(conv)
    inbox_db.commit()

    # Resume bot
    resume_res = resume_bot_conversation(conv.id, _seller=None, db=inbox_db)
    assert resume_res["bot_paused"] is False
    assert resume_res["status"] == "bot_resumed"

    inbox_db.refresh(conv)
    assert conv.bot_paused is False
    assert conv.bot_paused_at is None
    assert conv.bot_paused_by is None

    mock_request = MagicMock()
    mock_request.url.path = "/chat/message"
    mock_orchestrator = MagicMock()
    mock_orchestrator.process_event.return_value = AgentAction(
        agent="commerce",
        intent=Intent.other,
        response_text="Yes, how can I assist you with our catalog today?",
        confidence=0.95,
    )
    mock_request.app.state.orchestrator = mock_orchestrator

    inbound = IncomingMessage(
        customer_id=cust_id,
        channel="website",
        text="Can I see your products?",
        message_id="msg-cust-resume-2",
        timestamp=utcnow(),
    )

    result = process_incoming_message(inbound, mock_request, inbox_db)

    assert result["status"] == "success"
    assert result["action"]["response_text"] == "Yes, how can I assist you with our catalog today?"
    assert mock_orchestrator.process_event.call_count == 1


def test_internal_notes_isolated_from_customer_chat(inbox_db):
    """Internal notes are team-only and never leak into customer messages list."""
    conv = ConversationORM(
        customer_id="cust-401",
        channel="whatsapp",
    )
    inbox_db.add(conv)
    inbox_db.flush()

    # Customer chat messages
    inbox_db.add(MessageORM(
        conversation_id=conv.id,
        message_id="cm-1",
        sender="customer",
        text="I need this urgently.",
        timestamp=utcnow(),
    ))
    inbox_db.commit()

    # Add 2 internal notes
    note1 = add_internal_note(
        conv.id,
        InternalNotePayload(text="Verified customer address via phone call."),
        seller={"user_id": "alice@store.com"},
        db=inbox_db,
    )
    assert note1["author"] == "alice@store.com"
    assert note1["text"] == "Verified customer address via phone call."

    note2 = add_internal_note(
        conv.id,
        InternalNotePayload(text="Offer free express shipping if order value > 2000."),
        seller={"user_id": "manager@store.com"},
        db=inbox_db,
    )
    assert note2["author"] == "manager@store.com"

    # List notes endpoint
    notes_list = list_internal_notes(conv.id, _seller=None, db=inbox_db)
    assert len(notes_list) == 2
    assert notes_list[0]["text"] == "Verified customer address via phone call."
    assert notes_list[1]["text"] == "Offer free express shipping if order value > 2000."

    # Conversation history endpoint
    history = get_conversation_history(conv.id, _seller=None, db=inbox_db)
    assert len(history["notes"]) == 2
    # Verify notes are NOT in messages
    assert len(history["messages"]) == 1
    assert history["messages"][0]["text"] == "I need this urgently."


def test_canned_replies_crud_and_reply_usage(inbox_db):
    """Canned replies can be created, updated, listed, deleted, and sent in chat."""
    # Create canned replies
    canned1 = create_canned_reply(
        CannedReplyCreatePayload(
            shortcut="/shipping",
            title="Shipping policy",
            content="Standard delivery takes 3-5 business days across India.",
            category="shipping",
        ),
        _seller=None,
        db=inbox_db,
    )
    assert canned1["shortcut"] == "/shipping"
    assert canned1["title"] == "Shipping policy"

    # Create without leading slash (auto-prepended)
    canned2 = create_canned_reply(
        CannedReplyCreatePayload(
            shortcut="returns",
            title="Return window",
            content="Returns accepted within 7 days of delivery.",
            category="returns",
        ),
        _seller=None,
        db=inbox_db,
    )
    assert canned2["shortcut"] == "/returns"

    # Duplicate shortcut raises 409
    with pytest.raises(HTTPException) as conflict:
        create_canned_reply(
            CannedReplyCreatePayload(
                shortcut="/shipping",
                title="Another shipping",
                content="Different text",
            ),
            _seller=None,
            db=inbox_db,
        )
    assert conflict.value.status_code == 409

    # List canned replies
    all_canned = list_canned_replies(category=None, _seller=None, db=inbox_db)
    assert len(all_canned) == 2

    # Filter by category
    shipping_only = list_canned_replies(category="shipping", _seller=None, db=inbox_db)
    assert len(shipping_only) == 1
    assert shipping_only[0]["shortcut"] == "/shipping"

    # Update canned reply
    updated = update_canned_reply(
        canned1["id"],
        CannedReplyUpdatePayload(content="Updated: 2-3 business days delivery."),
        _seller=None,
        db=inbox_db,
    )
    assert updated["content"] == "Updated: 2-3 business days delivery."

    # Use canned reply in seller reply
    conv = ConversationORM(customer_id="cust-501", channel="website")
    inbox_db.add(conv)
    inbox_db.commit()

    reply_result = send_seller_reply(
        conv.id,
        SellerReplyPayload(canned_reply_id=canned1["id"]),
        _seller=None,
        db=inbox_db,
    )
    assert reply_result["status"] == "sent"
    assert reply_result["text"] == "Updated: 2-3 business days delivery."

    # Invalid canned reply id raises 404
    with pytest.raises(HTTPException) as not_found:
        send_seller_reply(
            conv.id,
            SellerReplyPayload(canned_reply_id=99999),
            _seller=None,
            db=inbox_db,
        )
    assert not_found.value.status_code == 404

    # Delete canned reply
    del_res = delete_canned_reply(canned2["id"], _seller=None, db=inbox_db)
    assert del_res["deleted"] is True
    assert len(list_canned_replies(category=None, _seller=None, db=inbox_db)) == 1


def test_sla_timers_calculation(monkeypatch):
    """SLA timers evaluate not_escalated, active, warning, breached, and resolved states."""
    monkeypatch.setattr(settings, "ESCALATION_SLA_MINUTES", 30)

    # 1. Unescalated conversation
    conv_ok = ConversationORM(customer_id="cust-sla-1", channel="website")
    sla_ok = compute_conversation_sla(conv_ok)
    assert sla_ok["status"] == "not_escalated"
    assert sla_ok["is_breached"] is False

    # 2. Freshly escalated (5 mins ago, 25 mins remaining)
    conv_active = ConversationORM(
        customer_id="cust-sla-2",
        channel="website",
        escalated_at=utcnow() - timedelta(minutes=5),
    )
    sla_active = compute_conversation_sla(conv_active)
    assert sla_active["status"] == "active"
    assert sla_active["is_breached"] is False
    assert sla_active["remaining_seconds"] is not None
    assert 1400 <= sla_active["remaining_seconds"] <= 1500

    # 3. Near SLA expiry (26 mins ago, 4 mins remaining, >= 80% threshold)
    conv_warning = ConversationORM(
        customer_id="cust-sla-3",
        channel="website",
        escalated_at=utcnow() - timedelta(minutes=26),
    )
    sla_warning = compute_conversation_sla(conv_warning)
    assert sla_warning["status"] == "warning"
    assert sla_warning["is_breached"] is False

    # 4. Breached (35 mins ago)
    conv_breached = ConversationORM(
        customer_id="cust-sla-4",
        channel="website",
        escalated_at=utcnow() - timedelta(minutes=35),
    )
    sla_breached = compute_conversation_sla(conv_breached)
    assert sla_breached["status"] == "breached"
    assert sla_breached["is_breached"] is True
    assert sla_breached["remaining_seconds"] == 0

    # 5. Resolved conversation
    conv_resolved = ConversationORM(
        customer_id="cust-sla-5",
        channel="website",
        escalated_at=utcnow() - timedelta(minutes=35),
        resolved_at=utcnow() - timedelta(minutes=2),
    )
    sla_resolved = compute_conversation_sla(conv_resolved)
    assert sla_resolved["status"] == "resolved"
    assert sla_resolved["is_breached"] is False


def test_seller_escalation_notifications(monkeypatch):
    """Notifications sent via Email and WhatsApp when configured."""
    # 1. Email notification test with mock SMTP
    mock_smtp_inst = MagicMock()
    mock_smtp_class = MagicMock(return_value=mock_smtp_inst)
    mock_smtp_inst.__enter__.return_value = mock_smtp_inst
    monkeypatch.setattr("smtplib.SMTP", mock_smtp_class)

    config_map = {
        "SMTP_HOST": "smtp.test.com",
        "SMTP_PORT": 587,
        "SMTP_USERNAME": "notifications@sellerpilot.ai",
        "SMTP_PASSWORD": "secret_smtp_pass",
        "SMTP_FROM_EMAIL": "alerts@sellerpilot.ai",
        "SELLER_ALERT_EMAIL": "owner@store.com",
        "SELLER_WHATSAPP_NUMBER": "+919876543210",
    }
    monkeypatch.setattr("core.notifications.tenant_setting", lambda k: config_map.get(k))

    mock_send_wa = MagicMock(return_value={"messages": [{"id": "wa_msg_123"}]})
    monkeypatch.setattr("core.notifications.meta_cloud.send_whatsapp_template", mock_send_wa)

    delivered = notify_new_escalation(
        conversation_id=42,
        customer_id="customer_wa_99",
        channel="whatsapp",
        reason="Customer requested human supervisor.",
    )

    assert delivered is True
    assert mock_smtp_inst.send_message.call_count == 1
    sent_email = mock_smtp_inst.send_message.call_args[0][0]
    assert sent_email["To"] == "owner@store.com"
    assert "Escalated" in sent_email["Subject"]
    assert "Customer requested human supervisor." in sent_email.get_content()

    assert mock_send_wa.call_count == 1
    args = mock_send_wa.call_args[0]
    assert args[0] == "+919876543210"
    assert "Conversation #42" in args[1]
    assert "Customer requested human supervisor." in args[1]


def test_meta_messaging_window_enforcement(inbox_db, monkeypatch):
    """Meta 24-hour customer service window allows reply within 24h and blocks reply after 24h."""
    monkeypatch.setattr("api.routes_chat._send_channel_reply", lambda *args: {"status": "ok"})

    # 1. Website channel: never restricted
    conv_web = ConversationORM(
        customer_id="cust-web",
        channel="website",
        created_at=utcnow() - timedelta(days=5),
        last_customer_message_at=utcnow() - timedelta(days=5),
    )
    inbox_db.add(conv_web)
    inbox_db.commit()
    window_web = compute_meta_messaging_window(conv_web)
    assert window_web["can_reply"] is True
    assert window_web["channel"] == "website"

    # Freeform seller reply succeeds on website
    web_reply = send_seller_reply(
        conv_web.id,
        SellerReplyPayload(text="Hello from seller on website"),
        _seller=None,
        db=inbox_db,
    )
    assert web_reply["status"] == "sent"

    # 2. WhatsApp channel within 24 hours: allowed
    conv_wa_open = ConversationORM(
        customer_id="cust-wa-open",
        channel="whatsapp",
        created_at=utcnow() - timedelta(hours=2),
        last_customer_message_at=utcnow() - timedelta(hours=2),
    )
    inbox_db.add(conv_wa_open)
    inbox_db.commit()
    window_open = compute_meta_messaging_window(conv_wa_open)
    assert window_open["can_reply"] is True
    assert window_open["remaining_hours"] is not None
    assert window_open["remaining_hours"] >= 21

    wa_reply = send_seller_reply(
        conv_wa_open.id,
        SellerReplyPayload(text="Hello within 24 hours!"),
        _seller=None,
        db=inbox_db,
    )
    assert wa_reply["status"] == "sent"

    # 3. Instagram channel after 24 hours: blocked with 422
    conv_ig_expired = ConversationORM(
        customer_id="cust-ig-expired",
        channel="instagram",
        created_at=utcnow() - timedelta(hours=26),
        last_customer_message_at=utcnow() - timedelta(hours=26),
    )
    inbox_db.add(conv_ig_expired)
    inbox_db.commit()
    window_expired = compute_meta_messaging_window(conv_ig_expired)
    assert window_expired["can_reply"] is False
    assert window_expired["remaining_hours"] == 0
    assert "Meta 24-hour customer service window is closed" in window_expired["reason"]

    with pytest.raises(HTTPException) as blocked:
        send_seller_reply(
            conv_ig_expired.id,
            SellerReplyPayload(text="Trying to reply after 24h"),
            _seller=None,
            db=inbox_db,
        )
    assert blocked.value.status_code == 422
    assert "Meta 24-hour customer service window is closed" in blocked.value.detail


def test_tenant_scoping_and_isolation(inbox_db):
    """Conversations, internal notes, and canned replies are isolated per tenant."""
    # Tenant Alpha
    token_alpha = current_tenant_id.set("tenant-alpha")
    conv_alpha = ConversationORM(
        customer_id="cust-alpha",
        channel="whatsapp",
        escalated_at=utcnow(),
        escalation_reason="Alpha escalation",
    )
    inbox_db.add(conv_alpha)
    inbox_db.flush()

    note_alpha = ConversationNoteORM(
        conversation_id=conv_alpha.id,
        author="alice@alpha.com",
        text="Alpha secret note",
    )
    inbox_db.add(note_alpha)

    canned_alpha = CannedReplyORM(
        shortcut="/hello",
        title="Alpha Welcome",
        content="Welcome to Alpha Store!",
    )
    inbox_db.add(canned_alpha)
    inbox_db.commit()

    # Verify visible in Alpha
    assert len(list_attention_queue(limit=50, offset=0, _seller=None, db=inbox_db)) == 1
    assert len(list_canned_replies(category=None, _seller=None, db=inbox_db)) == 1

    # Switch to Tenant Beta
    token_beta = current_tenant_id.set("tenant-beta")

    # Attention queue should be empty in Beta
    assert len(list_attention_queue(limit=50, offset=0, _seller=None, db=inbox_db)) == 0

    # Canned replies should be empty in Beta
    assert len(list_canned_replies(category=None, _seller=None, db=inbox_db)) == 0

    # Accessing Alpha conversation under Beta raises 404
    with pytest.raises(HTTPException) as not_found_conv:
        get_conversation_history(conv_alpha.id, _seller=None, db=inbox_db)
    assert not_found_conv.value.status_code == 404

    with pytest.raises(HTTPException) as not_found_notes:
        list_internal_notes(conv_alpha.id, _seller=None, db=inbox_db)
    assert not_found_notes.value.status_code == 404

    # Shortcut /hello can be created in Beta without conflict
    canned_beta = create_canned_reply(
        CannedReplyCreatePayload(
            shortcut="/hello",
            title="Beta Welcome",
            content="Welcome to Beta Store!",
        ),
        _seller=None,
        db=inbox_db,
    )
    assert canned_beta["shortcut"] == "/hello"
    assert canned_beta["title"] == "Beta Welcome"

    # Reset tenant tokens
    current_tenant_id.reset(token_beta)
    current_tenant_id.reset(token_alpha)
