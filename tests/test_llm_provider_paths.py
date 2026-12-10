"""Offline coverage for the shared image loader and the google-genai client paths.

GeminiClient became the only live provider on a Gemini-keyed deployment when the
project moved off the end-of-life google-generativeai SDK, so these tests pin the
behaviour that has no live counterpart in CI: the shared image rules, usage-field
reading, connection checks, and the fail-closed/fallback split.
"""

import json
from types import SimpleNamespace

import pytest

from core.config import settings
from core.llm import GeminiClient, LLMUnavailableError, load_prompt_images
from core.schemas import CaptionResult


def _png(path, size: int = 32) -> str:
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * size)
    return str(path)


def test_load_prompt_images_reads_disk_images_and_caps_at_five(tmp_path):
    paths = [_png(tmp_path / f"p{i}.png") for i in range(7)]
    images = load_prompt_images(paths)
    assert len(images) == 5
    assert {media for _, media in images} == {"image/png"}


def test_load_prompt_images_accepts_a_single_path_string(tmp_path):
    images = load_prompt_images(_png(tmp_path / "one.png"))
    assert len(images) == 1


def test_load_prompt_images_returns_nothing_without_a_path():
    assert load_prompt_images(None) == []


def test_load_prompt_images_rejects_a_missing_file(tmp_path):
    with pytest.raises(ValueError, match="unavailable"):
        load_prompt_images(str(tmp_path / "absent.png"))


def test_load_prompt_images_rejects_an_unsupported_media_type(tmp_path):
    doc = tmp_path / "notes.txt"
    doc.write_text("not an image", encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported media type"):
        load_prompt_images(str(doc))


def test_load_prompt_images_rejects_an_oversized_image(tmp_path):
    with pytest.raises(ValueError, match="5 MB or smaller"):
        load_prompt_images(_png(tmp_path / "big.png", size=5 * 1024 * 1024))


def test_load_prompt_images_reads_object_storage_paths(monkeypatch):
    import core.storage

    monkeypatch.setattr(
        core.storage.object_storage, "read", lambda path: (b"bytes", "image/jpeg")
    )
    assert load_prompt_images("s3://bucket/key.jpg") == [(b"bytes", "image/jpeg")]


def test_token_counts_tolerate_absent_and_singular_usage_fields():
    assert GeminiClient._token_counts(SimpleNamespace()) == (0, 0)
    plural = SimpleNamespace(
        usage_metadata=SimpleNamespace(prompt_token_count=5, candidates_token_count=3)
    )
    assert GeminiClient._token_counts(plural) == (5, 3)
    singular = SimpleNamespace(
        usage_metadata=SimpleNamespace(prompt_token_count=5, candidate_token_count=2)
    )
    assert GeminiClient._token_counts(singular) == (5, 2)


def test_check_connection_reports_missing_key_in_development():
    result = GeminiClient(api_key="").check_connection()
    assert result["ok"] is False
    assert "not configured" in result["error"]


def test_check_connection_fails_closed_without_mocks(monkeypatch):
    monkeypatch.setattr(settings, "USE_MOCKS", False)
    with pytest.raises(LLMUnavailableError):
        GeminiClient(api_key="").check_connection()


def test_check_connection_succeeds_and_records_the_call():
    client = GeminiClient(api_key="")
    client._client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(
                text="OK",
                usage_metadata=SimpleNamespace(
                    prompt_token_count=2, candidates_token_count=1
                ),
            )
        )
    )
    result = client.check_connection()
    assert result == {"ok": True, "model": client.model, "response": "OK"}
    assert client.last_error is None


def test_check_connection_reports_a_provider_error():
    def boom(**kwargs):
        raise RuntimeError("quota exhausted")

    client = GeminiClient(api_key="")
    client._client = SimpleNamespace(models=SimpleNamespace(generate_content=boom))
    result = client.check_connection()
    assert result["ok"] is False
    assert "quota exhausted" in result["error"]
    assert "quota exhausted" in (client.last_error or "")


def test_structured_output_without_a_key_falls_back_in_development():
    client = GeminiClient(api_key="")
    result = client.generate_structured_output("Describe it.", CaptionResult)
    assert isinstance(result, CaptionResult)
    assert "not configured" in (client.last_error or "")


def test_structured_output_without_a_key_fails_closed_in_production(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    with pytest.raises(LLMUnavailableError):
        GeminiClient(api_key="").generate_structured_output("Describe it.", CaptionResult)


def test_structured_output_falls_back_when_the_model_returns_invalid_json():
    client = GeminiClient(api_key="")
    client._client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(
                text="not json at all", usage_metadata=None
            )
        )
    )
    result = client.generate_structured_output("Describe it.", CaptionResult)
    assert isinstance(result, CaptionResult)
    assert "Gemini did not return valid JSON" in (client.last_error or "")


def test_structured_output_raises_in_production_when_the_live_call_fails(monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("transport reset")

    monkeypatch.setattr(settings, "APP_ENV", "production")
    client = GeminiClient(api_key="")
    client._client = SimpleNamespace(models=SimpleNamespace(generate_content=boom))
    with pytest.raises(LLMUnavailableError):
        client.generate_structured_output("Describe it.", CaptionResult)


def test_structured_output_records_a_successful_call_end_to_end():
    payload = {
        "caption": "Handcrafted in sterling silver.",
        "hashtags": ["#silver"],
        "voice_match_notes": "Matches the brand voice.",
    }
    client = GeminiClient(api_key="")
    client._client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(
                text=json.dumps(payload),
                usage_metadata=SimpleNamespace(
                    prompt_token_count=12, candidates_token_count=9
                ),
            )
        )
    )
    result = client.generate_structured_output("Describe it.", CaptionResult)
    assert result.caption == payload["caption"]
    assert client.last_error is None


def test_gemini_client_caps_how_long_a_customer_waits(monkeypatch):
    """A throttled model must not hold a chat turn for half a minute.

    Gemini answered 503 "high demand" on a live Telegram turn and the SDK's default
    retry ladder kept trying for ~35 seconds before the deterministic fallback ran,
    so the bot looked dead and the customer tapped the same button again.
    """
    from google import genai as real_genai

    captured: dict = {}

    class _FakeClient:
        def __init__(self, api_key=None, http_options=None):
            captured["http_options"] = http_options

    monkeypatch.setattr(real_genai, "Client", _FakeClient)

    GeminiClient(api_key="test-key")

    options = captured["http_options"]
    assert options is not None, "the client must be built with explicit http options"
    assert options.timeout == int(settings.GEMINI_TIMEOUT_SECONDS * 1000)
    assert options.timeout <= 15_000, "a customer should not wait 15s on one model call"
    assert options.retry_options.attempts == settings.GEMINI_MAX_ATTEMPTS
    assert options.retry_options.attempts <= 3
