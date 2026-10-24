from fastapi import HTTPException
from starlette.requests import Request

from core.config import Settings, settings


def test_settings_are_created_from_current_environment(monkeypatch):
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setenv("CORS_ORIGINS", "https://one.example, https://two.example")
    config = Settings(_env_file=None)
    assert config.PORT == 8123
    assert config.CORS_ORIGINS == ["https://one.example", "https://two.example"]


def test_production_settings_fail_fast_without_encryption_keys():
    config = Settings(_env_file=None, APP_ENV="production")
    try:
        config.validate_production()
    except ValueError as exc:
        assert "TENANT_ENCRYPTION_KEY" in str(exc)
        assert "PII_ENCRYPTION_KEY" in str(exc)
        assert "METRICS_TOKEN" in str(exc)
    else:
        raise AssertionError("Production settings unexpectedly passed without encryption keys")


def test_metrics_route_is_hidden_without_token(monkeypatch):
    from api.main import metrics

    monkeypatch.setattr(settings, "METRICS_TOKEN", "metrics-test-token")
    anonymous = Request({"type": "http", "method": "GET", "path": "/metrics", "headers": [], "query_string": b"", "server": ("test", 80), "client": ("test", 1), "scheme": "http", "http_version": "1.1"})
    try:
        metrics(anonymous)
    except HTTPException as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError("Anonymous metrics request should be hidden")
    authorized = Request({"type": "http", "method": "GET", "path": "/metrics", "headers": [(b"authorization", b"Bearer metrics-test-token")], "query_string": b"", "server": ("test", 80), "client": ("test", 1), "scheme": "http", "http_version": "1.1"})
    response = metrics(authorized)
    assert response.status_code == 200
    assert "sellerpilot_http_requests_total" in response.body.decode()
