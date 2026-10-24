# Repository instructions

SellerPilot AI is a Python 3.12 FastAPI application. Preserve fail-closed LLM behavior, catalog-grounded pricing and stock, verified webhook signatures, and per-channel/per-sender message ID scoping.

## Required checks

- Tests: `python -m pytest -q`
- Coverage gate (agents, api, core): `python -m pytest -q -m "not live" --cov=agents --cov=api --cov=core --cov-report=term-missing --cov-fail-under=85`
- Opt-in live provider tests: `python -m pytest -q -m live` (requires `ANTHROPIC_API_KEY`)
- Lint: `ruff check .`
- Types: `mypy --ignore-missing-imports core/config.py core/llm.py`
- Dependency audit: `pip-audit -r requirements.txt`
- Install development dependencies: `python -m pip install -r requirements-dev.txt`
- Run hooks: `pre-commit run --all-files`
- Refresh runtime lock: `pip-compile --generate-hashes --output-file requirements.txt requirements.in`
- Refresh dev lock: `pip-compile --generate-hashes --constraint requirements.txt --output-file requirements-dev.txt requirements-dev.in`
- Browser E2E: `python -m playwright install chromium` then `python -m pytest -q tests/e2e`

Keep runtime and development dependencies pinned in `requirements.txt` and `requirements-dev.txt`. Never commit `.env` files, credentials, local databases, logs, virtual environments, or seller product imagery. If a provider credential is needed, use an interface and fake in tests, then document the owner's setup steps.
