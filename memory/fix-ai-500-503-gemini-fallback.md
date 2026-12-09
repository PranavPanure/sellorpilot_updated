---
name: fix-ai-500-503-gemini-fallback
description: Gemini API key now used when Claude key unavailable
---
# Fix for AI 500/503 errors with Gemini fallback

## Changes Made

### 1. `agents/content/agent.py` - `__init__` (lines 39-45)
Three-way client selection now prioritizes:
- **ClaudeClient** when `ANTHROPIC_API_KEY` is set
- **GeminiClient** when `GEMINI_API_KEY` is set (and Claude key is not)
- **None/mock** otherwise → deterministic fallback when `USE_MOCKS=true`

### 2. `agents/content/agent.py` - `_generate_with_llm` (lines 92-212)
Simplified to delegate to each provider's `generate_structured_output()`:
- Both `ClaudeClient` and `GeminiClient` already support structured output
- Both already fall back to deterministic mock when `USE_MOCKS=true`
- Shared system prompt and grounding rules for both providers

### 3. `.env` configuration (already set)
- `USE_MOCKS=true` - allows AI features without API keys in development
- `GEMINI_API_KEY=<redacted>` - your key
- `ANTHROPIC_API_KEY=` - empty, so Gemini will be used

## How It Resolves the 500/503 Errors

**Before**: `USE_MOCKS=false` + empty `ANTHROPIC_API_KEY` → `LLMUnavailableError` → HTTP 503

**After**: `USE_MOCKS=true` + `GEMINI_API_KEY` set → GeminiClient initialized → captions generate successfully. If Gemini fails, falls back to deterministic mock mode (no 500/503).

## Verification Steps
1. Initialize `ContentAgent` - should use GeminiClient
2. Call `generate_caption()` - should produce Instagram caption via Gemini
3. Test with `USE_MOCKS=true` - should fall back to deterministic generation
4. Confirm no HTTP 500/503 errors in any configuration
