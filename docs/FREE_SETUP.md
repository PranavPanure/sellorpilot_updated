# Free LLM provider setup

SellerPilot uses Gemini by default through Google's OpenAI-compatible endpoint.
Set `GEMINI_API_KEY` to your Gemini credential; the application reads it
directly, so it does not need to be copied into `LLM_API_KEY`. `GEMINI_MODEL`
defaults to `gemini-2.5-flash`.

To select another OpenAI-compatible service, set `LLM_PROVIDER=openai`,
`LLM_API_KEY`, `LLM_BASE_URL`, and `LLM_MODEL` as shown below. To explicitly
use Anthropic instead, set `LLM_PROVIDER=anthropic` and configure
`ANTHROPIC_API_KEY` (and optionally `ANTHROPIC_MODEL`).

| Provider | Endpoint setting | Model setting |
| --- | --- | --- |
| Gemini | `GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai` | `GEMINI_MODEL=gemini-2.5-flash` |
| Groq | `LLM_BASE_URL=https://api.groq.com/openai/v1` | Use a currently available `LLM_MODEL` |
| OpenRouter | `LLM_BASE_URL=https://openrouter.ai/api/v1` | Use an `LLM_MODEL` ID ending in `:free` |
| Ollama | `LLM_BASE_URL=http://localhost:11434/v1` | Any installed `LLM_MODEL` |

Ollama's OpenAI-compatible endpoint does not require a real credential; set
`LLM_API_KEY` to any non-empty value. Keep credentials private and do not commit
them to the repository.

Provider free tiers, model availability, rate limits, and terms can change.
Hosted free tiers may log prompts, so avoid sending sensitive customer or seller
information unless the provider's data handling terms are appropriate.
