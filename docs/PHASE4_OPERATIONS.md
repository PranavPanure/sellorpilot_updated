# Tenant, migration and data operations

## Deploy prerequisites

- Run Python 3.12 and install `requirements.txt` (or `requirements-dev.txt` locally).
- Production must use PostgreSQL. Startup refuses SQLite in `APP_ENV=production`.
- Set `TENANT_ENCRYPTION_KEY` and `PII_ENCRYPTION_KEY` to independent Fernet keys. Keep them in the deployment secret manager and preserve them through backups/rotation; losing either key makes encrypted settings or customer data unreadable.
- Set the platform `PLATFORM_ADMIN_TOKEN`, Gemini API key (default provider) or the explicitly selected provider's credential, Meta app secret and webhook verification token.
- Configure S3 or R2 (`S3_BUCKET`, region/endpoint as needed) and an AWS-compatible credential source (instance role is preferred; otherwise use the platform secret store).
- Configure merchant profile, Meta access tokens and IDs, Razorpay keys, Shiprocket credentials and optional SMTP/brand voice through the encrypted tenant settings API.

## Provision a tenant

Send `POST /platform/tenants` with `X-Platform-Admin-Key` and a JSON body containing `name`, `slug`, `owner_email`, `owner_password` (12+ characters), and optional lowercase setting keys. The response returns an API key once. Store it securely. For workspace requests send both `X-Tenant-ID: <tenant_id>` and `Authorization: Bearer <api_key>`.

Update secrets with `PUT /tenant/settings` and `{"settings":{"razorpay_key_id":"..."}}`. Supported settings are listed in `api/routes_tenants.py`. `GET /tenant/settings` reports which values are configured without returning secret values.

## Migrations and recovery

Alembic migrations run at application startup through `init_db()`. Take a database backup first, particularly before applying the initial tenant migration to an existing merchant database. Existing rows are assigned to the `default` tenant. When encryption keys and legacy merchant environment values are present, the baseline migration encrypts/moves those values into the default tenant record and encrypts existing PII. Verify the migrated default tenant and test a restore before deleting old deployment environment variables.

Do not rotate encryption keys by replacing them directly. A key rotation requires decrypting existing values and re-encrypting them with the replacement key while retaining a recoverable backup.

## Customer rights and retention

Seller-authenticated `GET /privacy/customers/{customer_id}/export` exports a tenant's retained customer conversation and order information. `DELETE /privacy/customers/{customer_id}` removes conversation/message history and anonymizes customer details on retained order records. The scheduled retention sweep removes expired conversation histories and anonymizes old orders after `CUSTOMER_DATA_RETENTION_DAYS` (default 365).

The public `/privacy.html` and `/terms.html` are baseline service notices. Before commercial launch, the service operator must add its legal entity/contact, hosting region, subprocessors, retention/legal-basis details, customer grievance contact, and have counsel review the notices. Merchants remain responsible for their customer-facing notices and rights workflows.

## Webhooks and image uploads

- Meta webhook tenant resolution uses the incoming page ID or WhatsApp phone-number ID saved on each tenant. Keep the platform Meta app secret and webhook verification token in platform secrets.
- Configure each Razorpay webhook URL with `?tenant_id=<tenant_id>` so the correct tenant webhook secret is used.
- Product images are stored under `<tenant_id>/products/` object keys. APIs return short-lived presigned read URLs; do not make the bucket public.
- Configure Redis-backed rate-limit storage for multi-replica production deployments; the memory backend is process-local.
