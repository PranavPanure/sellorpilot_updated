"""Tests for the Telegram long-polling worker (development inbound transport).

Covered here:
- Polling stays off unless explicitly enabled, so the suite and production never poll
- Bot token resolution through tenant_setting, including the development env fallback
- A polled text message persisting a conversation, the customer message and the reply
- Offset advancing to update_id + 1, and surviving an update that fails to route
- Redelivery after a restart being idempotent via the existing update_id deduplication
- Telegram's 409 conflict (a webhook is registered) reported, not retried blindly
- Telegram bot tokens redacted from logs in both bare and api.telegram.org URL form

No literal credential-shaped strings appear in this file: the fake bot token is
assembled at runtime, because GitHub push protection blocks pushes that contain one.
"""

import asyncio
import json
import logging

import httpx
import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import app
from api.telegram_worker import (
    TelegramPollingConflict,
    poll_once,
    read_poll_token,
    resolve_poll_tenant_id,
)
from core.config import settings
from core.logging_redactor import redact_pii_string
from core.tenants import activate_tenant, encrypt_tenant_settings, hash_api_key
from db.agent_models import WebhookOutboxORM
from db.base import Base, get_db
from db.conversation_models import ConversationORM, MessageORM
from db.pii import customer_lookup_hash
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id


def fake_bot_token(bot_id: str = "8" * 10) -> str:
    """Assemble a credential-shaped but fake Telegram token at runtime.

    Never written as a literal: a <digits>:<alnum> literal in the tree trips GitHub
    push protection, and that cost this repo a rewrite once already.
    """
    secret = "".join(chr(ord("A") + (i % 26)) for i in range(35))
    return bot_id + ":" + secret


@pytest.fixture
def poll_env(monkeypatch):
    """Single tenant with a Telegram bot configured, plus an in-memory database."""
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "TENANT_ENCRYPTION_KEY", "u-f8T9Y8eO6_j_j_9J_e9O_j_j_9J_e9O_j_j_9J_e8=")
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEY", "u-f8T9Y8eO6_j_j_9J_e9O_j_j_9J_e9O_j_j_9J_e8=")
    monkeypatch.setattr(settings, "TELEGRAM_POLL_TIMEOUT_SECONDS", 0)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)

    # The worker opens its own sessions rather than taking a FastAPI dependency, so
    # point its session factory at the in-memory engine.
    monkeypatch.setattr("api.telegram_worker.SessionLocal", TestSession)

    def override_get_db():
        db = TestSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    token = current_tenant_id.set("tenant-poll")
    db = TestSession()
    try:
        tenant = TenantORM(
            id="tenant-poll",
            name="Polling Store",
            slug="tenant-poll",
            encrypted_settings=encrypt_tenant_settings({
                "TELEGRAM_BOT_TOKEN": fake_bot_token(),
                "TELEGRAM_BOT_USERNAME": "PollingStoreBot",
                "STORE_NAME": "Polling Store",
            }),
            api_key_hash=hash_api_key("poll-test-key"),
        )
        db.add(tenant)
        db.commit()

        class MockOrchestrator:
            """Stands in for the LLM-backed orchestrator; reply text is asserted below."""

            def process_event(self, event):
                from core.schemas import AgentAction, Intent
                return AgentAction(
                    agent="commerce",
                    intent=Intent.other,
                    response_text="Thanks for messaging Polling Store!",
                    confidence=1.0,
                )

        prev_orchestrator = getattr(app.state, "orchestrator", None)
        app.state.orchestrator = MockOrchestrator()

        sent: list[dict] = []
        monkeypatch.setattr(
            "core.channels.TelegramChannel.send_text",
            lambda self, recipient_id, text: sent.append({"chat_id": recipient_id, "text": text}) or {"ok": True},
        )
        monkeypatch.setattr(
            "core.channels.TelegramChannel.send_buttons",
            lambda self, recipient_id, text, buttons: sent.append(
                {"chat_id": recipient_id, "text": text, "buttons": buttons}
            ) or {"ok": True},
        )

        yield {"db": db, "session_factory": TestSession, "sent": sent, "tenant_id": "tenant-poll"}
    finally:
        app.state.orchestrator = prev_orchestrator
        db.close()
        current_tenant_id.reset(token)
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def _get_updates_client(batches: list[list[dict]], calls: list[dict] | None = None) -> httpx.AsyncClient:
    """AsyncClient whose getUpdates returns each batch in turn, then nothing."""
    queue = list(batches)

    async def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(json.loads(request.content))
        result = queue.pop(0) if queue else []
        return httpx.Response(200, json={"ok": True, "result": result})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _text_update(update_id: int, chat_id: int, text: str, message_id: int = 1) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "chat": {"id": chat_id, "type": "private"},
            "text": text,
        },
    }


def test_polling_disabled_by_default():
    """The polling transport is opt-in, so the suite and production never start it."""
    fresh = type(settings)(_env_file=None)
    assert fresh.TELEGRAM_POLLING_ENABLED is False
    # And the token field exists so tenant_setting's dev fallback can resolve it.
    assert fresh.TELEGRAM_BOT_TOKEN == ""


def test_suite_never_polls_the_real_bot_api():
    """conftest must neutralise a developer's .env before any TestClient boots.

    TestClient runs the application lifespan, which starts the polling worker whenever
    TELEGRAM_POLLING_ENABLED is set. With polling enabled in .env the suite long-polled
    the developer's live bot, stealing updates from their running app and provoking 409
    conflicts on both sides. The blank token matters too: tenant_setting's development
    fallback would otherwise resolve the real one for a tenant the test database lacks.
    """
    assert settings.TELEGRAM_POLLING_ENABLED is False, (
        "tests/conftest.py must keep TELEGRAM_POLLING_ENABLED false"
    )
    assert settings.TELEGRAM_BOT_TOKEN == "", (
        "tests/conftest.py must blank TELEGRAM_BOT_TOKEN"
    )


def test_poll_tenant_defaults_to_single_tenant_id(monkeypatch):
    """The dev poller delivers into TENANT_ID unless a tenant is named explicitly."""
    monkeypatch.setattr(settings, "TENANT_ID", "store-7")
    monkeypatch.setattr(settings, "TELEGRAM_POLL_TENANT_ID", "")
    assert resolve_poll_tenant_id() == "store-7"

    monkeypatch.setattr(settings, "TELEGRAM_POLL_TENANT_ID", "other-store")
    assert resolve_poll_tenant_id() == "other-store"


def test_token_read_from_env_fallback_in_development(poll_env, monkeypatch):
    """A token in .env resolves for a tenant that has none stored, for local dev."""
    env_token = fake_bot_token(bot_id="9" * 9)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", env_token)

    # An unknown tenant has no encrypted settings, so tenant_setting falls through to env.
    assert read_poll_token("tenant-without-settings") == env_token

    # A tenant with a stored token keeps using its own, not the env one.
    assert read_poll_token("tenant-poll") == fake_bot_token()


def test_unreadable_tenant_settings_do_not_crash_the_worker(poll_env, monkeypatch, caplog):
    """An undecryptable tenant yields no token instead of raising.

    read_poll_token runs inside the worker task started from the application lifespan. If
    it raises, the exception escapes the task and surfaces as a failure of whatever the
    app does next: it broke app shutdown and took an unrelated auth test down with it.
    Polling being unavailable must never take the app with it.
    """
    import api.telegram_worker as worker

    def explode(_db, _tenant_id):
        raise InvalidToken()

    monkeypatch.setattr(worker, "activate_tenant", explode)

    with caplog.at_level(logging.ERROR):
        assert read_poll_token("tenant-poll") == ""

    assert any("will not decrypt" in r.getMessage() for r in caplog.records)


def test_worker_exits_quietly_when_no_token_can_be_read(poll_env, monkeypatch):
    """With no readable token the worker returns instead of looping or raising."""
    import api.telegram_worker as worker

    monkeypatch.setattr(worker, "read_poll_token", lambda _tenant_id: "")

    def fail_if_called(*_a, **_k):
        raise AssertionError("the worker must not call Telegram without a token")

    monkeypatch.setattr(worker.httpx, "AsyncClient", fail_if_called)

    # Completes rather than hanging on the poll loop or propagating an exception.
    asyncio.run(asyncio.wait_for(worker.telegram_polling_worker(app), timeout=5))


def test_polled_message_persists_conversation_and_sends_reply(poll_env):
    """A polled text message lands in the inbox and the generated reply goes back out."""
    client = _get_updates_client([[_text_update(5001, 424242, "Do you have silver rings?")]])

    async def run():
        async with client:
            return await poll_once(client, fake_bot_token(), None, app, "tenant-poll")

    next_offset = asyncio.run(run())

    # Offset advanced past the consumed update.
    assert next_offset == 5002

    db = poll_env["session_factory"]()
    try:
        with activate_tenant(db, "tenant-poll"):
            lookup = customer_lookup_hash("424242", "tenant-poll")
            conv = db.query(ConversationORM).filter_by(
                customer_id_hash=lookup, channel="telegram",
            ).first()
            assert conv is not None, "polled message did not create a Telegram conversation"
            assert conv.channel == "telegram"

            messages = db.query(MessageORM).filter_by(conversation_id=conv.id).all()
            senders = {m.sender for m in messages}
            assert "customer" in senders
            assert "agent" in senders
            assert any("silver rings" in (m.text or "") for m in messages if m.sender == "customer")
    finally:
        db.close()

    # The reply was delivered back to the same Telegram chat.
    assert poll_env["sent"], "no outbound Telegram message was sent"
    assert poll_env["sent"][-1]["chat_id"] == "424242"
    assert "Polling Store" in poll_env["sent"][-1]["text"]


def test_poll_passes_offset_and_allowed_updates(poll_env):
    """getUpdates is called with the confirming offset and only the updates we route."""
    calls: list[dict] = []
    client = _get_updates_client([[], []], calls=calls)

    async def run():
        async with client:
            await poll_once(client, fake_bot_token(), None, app, "tenant-poll")
            return await poll_once(client, fake_bot_token(), 777, app, "tenant-poll")

    asyncio.run(run())

    assert "offset" not in calls[0], "first poll should not confirm an unknown offset"
    assert calls[1]["offset"] == 777
    for call in calls:
        assert call["allowed_updates"] == ["message", "callback_query"]


def test_redelivered_update_is_deduplicated(poll_env):
    """A restart may refetch an update; deduplication keeps the replay harmless."""
    update = _text_update(6001, 555666, "Hello again")

    async def run():
        async with _get_updates_client([[update]]) as c1:
            await poll_once(c1, fake_bot_token(), None, app, "tenant-poll")
        async with _get_updates_client([[update]]) as c2:
            await poll_once(c2, fake_bot_token(), None, app, "tenant-poll")

    asyncio.run(run())

    db = poll_env["session_factory"]()
    try:
        with activate_tenant(db, "tenant-poll"):
            outbox = db.query(WebhookOutboxORM).filter_by(
                event_key="telegram:tenant-poll:6001",
            ).all()
            assert len(outbox) == 1, "update_id was not deduplicated across redelivery"

            lookup = customer_lookup_hash("555666", "tenant-poll")
            conv = db.query(ConversationORM).filter_by(
                customer_id_hash=lookup, channel="telegram",
            ).first()
            customer_msgs = db.query(MessageORM).filter_by(
                conversation_id=conv.id, sender="customer",
            ).all()
            assert len(customer_msgs) == 1, "redelivered update stored the message twice"
    finally:
        db.close()


def test_offset_advances_past_update_that_fails_to_route(poll_env, monkeypatch):
    """One unroutable update must not wedge the loop on the same offset forever."""
    def explode(*args, **kwargs):
        raise RuntimeError("routing blew up")

    monkeypatch.setattr("api.telegram_worker.route_update", explode)
    client = _get_updates_client([[_text_update(7001, 111222, "boom")]])

    async def run():
        async with client:
            return await poll_once(client, fake_bot_token(), None, app, "tenant-poll")

    assert asyncio.run(run()) == 7002


@pytest.mark.parametrize("description", [
    "Conflict: can't use getUpdates method while webhook is active",
    "Conflict: terminated by other getUpdates request; make sure that only one bot instance is running",
])
def test_409_conflict_reports_telegrams_reason_and_both_remedies(poll_env, description):
    """Telegram returns 409 for two different causes, so do not guess which one it is.

    A message that only mentions a webhook sends you hunting one that does not exist
    when the real cause is a second instance polling the same bot.
    """
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={
            "ok": False,
            "error_code": 409,
            "description": description,
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await poll_once(client, fake_bot_token(), None, app, "tenant-poll")

    with pytest.raises(TelegramPollingConflict) as excinfo:
        asyncio.run(run())

    message = str(excinfo.value)
    # Telegram's own words are passed through, so the actual cause is visible.
    assert description in message
    # Both remedies are named, whichever cause it was.
    assert "deleteWebhook" in message
    assert "polling" in message.lower()


def test_409_conflict_survives_an_unparseable_body(poll_env):
    """A 409 with a non-JSON body still raises the conflict rather than a parse error."""
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, content=b"<html>gateway</html>")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await poll_once(client, fake_bot_token(), None, app, "tenant-poll")

    with pytest.raises(TelegramPollingConflict):
        asyncio.run(run())


def test_group_chat_update_is_ignored_when_polled(poll_env):
    """Group and channel updates are rejected on the polling path too, not just webhooks."""
    group_update = {
        "update_id": 8001,
        "message": {
            "message_id": 3,
            "chat": {"id": -100123, "type": "supergroup"},
            "text": "spam in a group",
        },
    }
    client = _get_updates_client([[group_update]])

    async def run():
        async with client:
            return await poll_once(client, fake_bot_token(), None, app, "tenant-poll")

    assert asyncio.run(run()) == 8002
    assert poll_env["sent"] == [], "a group message should not receive a bot reply"


@pytest.mark.parametrize("bot_id", ["8" * 8, "8" * 9, "8" * 10, "8" * 12])
def test_bot_tokens_redacted_from_logs(bot_id):
    """Bot tokens never survive log redaction, at any bot-id length Telegram issues."""
    token = fake_bot_token(bot_id=bot_id)
    secret = token.split(":", 1)[1]

    bare = redact_pii_string(f"configured token {token} loaded")
    assert secret not in bare
    assert "[REDACTED_TOKEN]" in bare

    # httpx errors carry the full request URL, where "bot" precedes the token.
    url = redact_pii_string(f"POST https://api.telegram.org/bot{token}/sendMessage failed")
    assert secret not in url
    assert bot_id not in url
    assert "api.telegram.org" in url, "the host should stay readable for debugging"


def test_redaction_leaves_ordinary_numbers_alone():
    """Order ids and chat ids are not tokens and must stay legible in logs."""
    assert "1234567890" in redact_pii_string("order 1234567890 dispatched")
    assert "123456789" in redact_pii_string("chat_id 123456789 replied")
