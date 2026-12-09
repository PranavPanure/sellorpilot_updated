---
name: gemini-client-selection
description: Three-way LLM client selection: Claude → Gemini → None/mock
---
# Three-way LLM client selection

## Configuration
- `.env`: `USE_MOCKS=true`, `GEMINI_API_KEY=<redacted>`, `ANTHROPIC_API_KEY=` (empty)
- `core/config.py`: `GEMINI_API_KEY: str = ""`, `GEMINI_MODEL: str = "gemini-1.5-flash"`

## Client selection logic in `agents/content/agent.py:__init__`
1. **ClaudeClient** if `settings.ANTHROPIC_API_KEY` is configured
2. **GeminiClient** if `settings.GEMINI_API_KEY` is configured (and Claude key is not)
3. **None/mock** otherwise — falls back to deterministic mode when `USE_MOCKS=true`

## `_generate_with_llm` method
- Builds shared system prompt and user prompt
- Delegates to each provider's `generate_structured_output()` method
- Both `ClaudeClient` and `GeminiClient` already handle JSON mode / tool use internally
- Both fall back to deterministic mock when `USE_MOCKS=true` and API calls fail

## Flow
1. `generate_caption()` → checks `self.llm_client is not None`
2. Calls `_generate_with_llm()` → uses provider's structured output method
3. If that fails and `USE_MOCKS=true` → falls back to `_generate_deterministic_caption()`
4. If that fails and not in production/mock mode → raises `LLMUnavailableError` (HTTP 503)
