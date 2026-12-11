"""Phase 5 account and browser-session security regression coverage."""
import hashlib

import pytest
import secrets
import uuid

from fastapi.testclient import TestClient

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.config import settings
from core.passwords import hash_password, verify_password
from core.security import create_auth_session
from db.base import Base
from db.tenant_models import AuthSessionORM


def test_new_passwords_use_argon2_and_legacy_hashes_upgrade():
    password = "a long secure passphrase"
    encoded = hash_password(password)
    assert encoded.startswith("$argon2id$")
    assert verify_password(password, encoded) == (True, None)
    assert verify_password("wrong password", encoded) == (False, None)

    salt = secrets.token_bytes(16)
    legacy_digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000).hex()
    valid, replacement = verify_password(password, f"pbkdf2_sha256${salt.hex()}${legacy_digest}")
    assert valid and replacement and replacement.startswith("$argon2id$")


def test_browser_session_stores_only_hashed_secrets_and_expires():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        token, csrf, session = create_auth_session(db, tenant_id="store-a", user_id=1)
        db.flush()
        persisted = db.query(AuthSessionORM).one()
        assert token not in persisted.token_hash
        assert csrf not in persisted.csrf_hash
        assert persisted.token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert persisted.csrf_hash == hashlib.sha256(csrf.encode()).hexdigest()
        # The window is configurable now; what matters is that one is set and that
        # it is long enough not to interrupt ordinary work. It used to be a flat 45
        # minutes from login with no renewal, which logged sellers out mid-task.
        window = (persisted.expires_at - persisted.created_at).total_seconds()
        assert window == pytest.approx(settings.SESSION_IDLE_MINUTES * 60, abs=60)
        assert window > 0, "a session with no expiry is a session that never ends"
        assert session.tenant_id == "store-a"
    engine.dispose()


def test_workspace_has_password_login_and_no_shared_token_prompt():
    from pathlib import Path

    html = Path("web/index.html").read_text(encoding="utf-8")
    script = Path("web/app.js").read_text(encoding="utf-8")
    assert 'type="email"' in html
    assert 'data-auth-mode="register"' in html
    assert "seller-token" not in html
    assert "sessionStorage" not in script
    assert "seller_csrf" in script


def test_register_login_tenant_session_csrf_and_logout(monkeypatch):
    from api.main import app
    from core.config import settings
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, "TENANT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "APP_ENV", "development")
    store_id = f"phase5-{uuid.uuid4().hex[:10]}"
    email = f"owner-{uuid.uuid4().hex[:8]}@example.test"
    with TestClient(app) as client:
        registered = client.post("/auth/register", json={"store_name":"Test Store", "tenant_id":store_id,
            "email":email, "password":"a strong test password 123", "accept_terms":True})
        assert registered.status_code == 201
        assert registered.json()["role"] == "owner"
        assert "httponly" in registered.headers["set-cookie"].lower()
        headers = {"X-Tenant-ID": store_id}
        assert client.get("/auth/me", headers=headers).json()["email"] == email
        assert client.get("/auth/me", headers={"X-Tenant-ID":"another-store"}).status_code == 401
        client.post("/auth/logout", headers={**headers, "X-CSRF-Token":client.cookies["seller_csrf"]})
        assert client.get("/auth/me", headers=headers).status_code == 401
