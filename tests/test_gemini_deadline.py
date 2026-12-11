"""Gemini rejects a deadline under ten seconds instead of honouring it.

The default was eight. Every live generation came back 400 INVALID_ARGUMENT -
"Manually set deadline 8s is too short" - in about a tenth of a second, so the
model never answered at all and only the deterministic fallback ever replied.
A timeout meant to protect a waiting customer was removing the answer.
"""
from core.config import settings
from core.llm import GEMINI_MIN_DEADLINE_SECONDS, gemini_deadline_ms


def test_a_too_eager_timeout_is_raised_to_what_gemini_accepts(monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_TIMEOUT_SECONDS", 8)
    assert gemini_deadline_ms() == GEMINI_MIN_DEADLINE_SECONDS * 1000


def test_a_generous_timeout_is_left_alone(monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_TIMEOUT_SECONDS", 45)
    assert gemini_deadline_ms() == 45_000


def test_the_shipped_default_is_already_acceptable():
    """The floor is a safety net, not the thing doing the work."""
    assert settings.GEMINI_TIMEOUT_SECONDS >= GEMINI_MIN_DEADLINE_SECONDS, (
        "the default would be rejected by Gemini and rely on the clamp to save it"
    )


def test_the_deadline_is_sent_in_milliseconds():
    """HttpOptions takes milliseconds; seconds here would mean a 10ms deadline."""
    assert gemini_deadline_ms() >= 10_000
