# Free LLM provider setup

SellerPilot supports Anthropic and OpenAI-compatible chat-completion providers.
For an OpenAI-compatible service, set `LLM_PROVIDER=openai`, set `LLM_API_KEY`
to the provider credential, and configure `LLM_BASE_URL` and `LLM_MODEL` as
shown below. The `LLM_MODEL` value is optional; the application defaults to
`gpt-4o-mini` if it is omitted.

| Provider | `LLM_BASE_URL` | `LLM_MODEL` |
| --- | --- | --- |
| Gemini | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.5-flash` |
| Groq | `https://api.groq.com/openai/v1` | Use a currently available model ID |
| OpenRouter | `https://openrouter.ai/api/v1` | Use a model ID ending in `:free` |
| Ollama | `http://localhost:11434/v1` | Any model installed in Ollama |

Ollama's OpenAI-compatible endpoint does not require a real credential; set
`LLM_API_KEY` to any non-empty value. Keep credentials private and do not commit
them to the repository.

Provider free tiers, model availability, rate limits, and terms can change.
Hosted free tiers may log prompts, so avoid sending sensitive customer or seller
information unless the provider's data handling terms are appropriate.
