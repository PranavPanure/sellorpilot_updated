# Authentication and Seller Workspace

Seller accounts use email/password credentials hashed with Argon2id. New browser
sessions are opaque random secrets; only their SHA-256 hashes are stored in the
database. Sessions expire after 45 minutes, are revocable, and require the
double-submit CSRF cookie/header on state-changing requests. Existing tenant API
keys remain available for server-to-server clients; the website no longer asks
for an API key.

## Platform setup

Set `TENANT_ENCRYPTION_KEY` to a unique Fernet key before allowing store
registration or saving merchant settings. Generate one with
`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
Keep the key in the deployment secret manager and back it up securely: encrypted
merchant credentials cannot be recovered without it. Production also requires
PostgreSQL and `PII_ENCRYPTION_KEY` as described in `SECURITY.md`.

Store owners can paste approved caption examples in onboarding; they are stored
with encrypted tenant settings. The catalog accepts CSV files with `name`,
`price`, `category`, and `quantity` columns; optional columns include
`product_id`, `material`, `description`, and `low_stock_threshold`.

## Browser test setup

Install development dependencies, then run `python -m playwright install chromium`
and `python -m pytest -q tests/e2e`. The E2E test skips when Playwright or its
Chromium browser is not installed; backend and UI contract tests remain part of
the regular `python -m pytest -q` suite.

## External connections

Meta OAuth, Meta Cloud, Anthropic, Razorpay, Shiprocket, SMTP, and object-storage
features require credentials and business permissions from the product owner.
Those credentials are intentionally not embedded in this repository. Integration
setup is not considered complete until credentials are entered in the deployment
secret manager or the tenant's encrypted settings and tested against the provider.
