"""Provider selection and readiness coverage for the default Gemini configuration."""

import pytest
from fastapi import HTTPException

from api.main import check_llm, llm_status, readiness_check
from core.config import Settings, settings
from core.llm import ClaudeClient, claude_client

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"


def _clear_llm_environment(monkeypatch):
    for name in (
        "LLM_PROVIDER",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "GEMINI_BASE_URL",
        "LLM_API_KEY",
        "LLM_MODEL",
        "LLM_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def test_gemini_is_default_and_uses_its_dedicated_key_and_model(monkeypatch):
    _clear_llm_environment(monkeypatch)
    config = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-gemini-key",
        GEMINI_MODEL="gemini-test-model",
        ANTHROPIC_API_KEY="test-anthropic-key",
    )

    assert config.LLM_PROVIDER == "gemini"
    assert config.llm_api_key == "test-gemini-key"
    assert config.llm_model_name == "gemini-test-model"
    assert config.llm_base_url == GEMINI_BASE_URL
    assert config.llm_uses_openai_compatible_api


def test_gemini_default_does_not_fall_back_to_anthropic(monkeypatch):
    _clear_llm_environment(monkeypatch)
    config = Settings(_env_file=None, ANTHROPIC_API_KEY="test-anthropic-key")

    assert config.LLM_PROVIDER == "gemini"
    assert config.llm_api_key == ""
    assert config.llm_model_name == "gemini-2.5-flash"
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            TENANT_ENCRYPTION_KEY="tenant-key",
            PII_ENCRYPTION_KEY="pii-key",
            METRICS_TOKEN="metrics-token",
            META_APP_SECRET="meta-secret",
            META_WEBHOOK_VERIFY_TOKEN="meta-verify-token",
            PLATFORM_ADMIN_TOKEN="admin-token",
            ANTHROPIC_API_KEY="test-anthropic-key",
        ).validate_production()


def test_anthropic_remains_an_explicit_provider_override(monkeypatch):
    _clear_llm_environment(monkeypatch)
    config = Settings(
        _env_file=None,
        LLM_PROVIDER="anthropic",
        ANTHROPIC_API_KEY="test-anthropic-key",
        ANTHROPIC_MODEL="claude-test-model",
    )

    assert config.llm_api_key == "test-anthropic-key"
    assert config.llm_model_name == "claude-test-model"
    assert not config.llm_uses_openai_compatible_api


def test_gemini_connection_check_uses_httpx_and_gemini_configuration(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-test-model")
    monkeypatch.setattr(settings, "GEMINI_BASE_URL", GEMINI_BASE_URL)
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "USE_MOCKS", False)
    captured = {}

    class FakeResponse:
        status_code = 200
        headers = {}

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}], "usage": {}}

        def raise_for_status(self):
            pass

    class FakeClient:
        def post(self, path, json):
            captured["path"] = path
            captured["payload"] = json
            return FakeResponse()

    def fake_httpx_client(**kwargs):
        captured["client"] = kwargs
        return FakeClient()

    monkeypatch.setattr("httpx.Client", fake_httpx_client)
    monkeypatch.setattr(
        "anthropic.Anthropic",
        lambda **_kwargs: pytest.fail("Gemini must not initialize the Anthropic client"),
    )
    client = ClaudeClient()
    monkeypatch.setattr(client, "_record_call", lambda *_args, **_kwargs: None)

    result = client.check_connection()

    assert result["ok"] is True
    assert result["provider"] == "gemini"
    assert result["model"] == "gemini-test-model"
    assert captured["client"]["base_url"] == GEMINI_BASE_URL
    assert captured["client"]["headers"] == {"Authorization": "Bearer test-gemini-key"}
    assert captured["path"] == "/chat/completions"
    assert captured["payload"]["model"] == "gemini-test-model"


def test_status_readiness_and_test_live_ai_report_selected_gemini(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-test-model")
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "USE_MOCKS", False)
    class FakeResponse:
        status_code = 200
        headers = {}

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}], "usage": {}}

        def raise_for_status(self):
            pass

    class FakeClient:
        def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(claude_client, "_client", FakeClient())
    monkeypatch.setattr(claude_client, "model", "gemini-test-model")
    monkeypatch.setattr(claude_client, "_record_call", lambda *_args, **_kwargs: None)

    status = llm_status(None)
    assert status["configured"] is True
    assert status["provider"] == "gemini"
    assert status["model"] == "gemini-test-model"
    assert status["client_ready"] is True

    class FakeQuery:
        def filter_by(self, **_kwargs):
            return self

        def filter(self, *_args):
            return self

        def first(self):
            return None

        def count(self):
            return 0

    class FakeDB:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def query(self, *_args):
            return FakeQuery()

    monkeypatch.setattr("api.main.SessionLocal", FakeDB)
    monkeypatch.setattr("api.main.health_check", lambda: {"database_healthy": True})
    monkeypatch.setattr("api.main.tenant_setting", lambda _name: None)
    readiness = readiness_check()
    assert readiness["llm_provider"] == "gemini"
    assert readiness["llm_model"] == "gemini-test-model"
    assert readiness["checks"]["live_llm"] is True

    result = check_llm(None)
    assert result["ok"] is True
    assert result["provider"] == "gemini"
    assert result["model"] == "gemini-test-model"
