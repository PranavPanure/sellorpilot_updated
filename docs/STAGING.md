# SellerPilot Staging Environment Guide

This document describes the configuration, deployment, validation, and maintenance of the **SellerPilot Staging Environment** (`APP_ENV=staging`).

---

## 1. Overview & Architecture

The staging environment mirrors production architecture with strict isolation to provide 1:1 behavioral parity without contaminating production data or live merchant storefronts.

```
                  ┌───────────────────────────────┐
                  │      Reverse Proxy (Traefik)  │
                  └───────────────┬───────────────┘
                                  │ Port 8001
                  ┌───────────────▼───────────────┐
                  │   FastAPI App (Staging)       │
                  │   - Webhook Ingestion         │
                  │   - PII-Redacting JSON Logs   │
                  │   - Prometheus /metrics       │
                  └───┬───────────────────────┬───┘
                      │                       │
      Enqueues Jobs   │                       │ Database Queries
                      ▼                       ▼
            ┌──────────────────┐    ┌──────────────────┐
            │  Redis 7.4 (DB 1)│    │ PostgreSQL 16    │
            │  - Queue         │    │ (sellerpilot_    │
            │  - Delayed ZSET  │    │  staging)        │
            │  - DLQ           │    └────────▲─────────┘
            └─────────┬────────┘             │
                      │                      │
       Consumes Jobs  │                      │ Dispatches State
                      ▼                      │
            ┌──────────────────┐             │
            │  Worker Process  │─────────────┘
            │  - Outbox Worker │
            │  - Webhook Worker│
            │  - Schedulers    │
            └──────────────────┘
```

---

## 2. Configuration & Secrets

Staging configuration is managed via `.env.staging` (derived from `.env.staging.example`).

### Required Environment Variables

| Variable | Description | Example / Format |
| :--- | :--- | :--- |
| `APP_ENV` | Application environment identifier | `staging` |
| `DATABASE_URL` | PostgreSQL connection string | `postgresql+psycopg://user:pwd@db:5432/sellerpilot_staging` |
| `REDIS_URL` | Redis connection URL | `redis://redis:6379/1` |
| `TENANT_ENCRYPTION_KEY` | 32-byte Fernet key for tenant settings | `Fernet.generate_key().decode()` |
| `PII_ENCRYPTION_KEY` | 32-byte Fernet key for customer PII | `Fernet.generate_key().decode()` |
| `PLATFORM_ADMIN_TOKEN` | Bearer token for platform admin APIs | 32+ character hex string |
| `METRICS_TOKEN` | Bearer token for `/metrics` exposition | 32+ character hex string |
| `SENTRY_DSN` | Sentry project DSN for error telemetry | `https://...@sentry.io/...` |

---

## 3. Deployment Instructions

### Step 1: Prepare Environment File
```bash
cp .env.staging.example .env.staging
# Edit .env.staging and set strong passwords and encryption keys
```

### Step 2: Build and Launch Services
```bash
docker compose -f compose.staging.yaml --env-file .env.staging up -d --build
```

### Step 3: Verify Container Health
```bash
docker compose -f compose.staging.yaml ps
```
All containers (`db`, `redis`, `app`, `worker`) must report `healthy` or `running`.

---

## 4. Verification & Smoke Testing

### A. Health Check
```bash
curl -s http://localhost:8001/health | jq .
```
Expected output:
```json
{
  "status": "healthy",
  "environment": "staging",
  "database_backend": "postgresql",
  "database_healthy": true
}
```

### B. Readiness Check
```bash
curl -s http://localhost:8001/health/ready | jq .
```

### C. Webhook Ingestion & Queue Test
```bash
# Ingest mock Shopify webhook
curl -i -X POST http://localhost:8001/webhooks/shopify/default \
  -H "Content-Type: application/json" \
  -H "X-Shopify-Hmac-Sha256: <valid_hmac>" \
  -H "X-Shopify-Topic: products/update" \
  -d '{"id": 101, "title": "Staging Test Product"}'
```
Expected HTTP response: `200 OK`
```json
{
  "status": "queued",
  "job_id": "...",
  "topic": "products/update"
}
```

### D. DLQ Status Check
```bash
curl -s -H "Authorization: Bearer <PLATFORM_ADMIN_TOKEN>" http://localhost:8001/admin/queue/status | jq .
```

---

## 5. Staging-Specific Policies

1. **Sandboxed Integrations**:
   - Meta Cloud WhatsApp/Instagram runs against Meta Test App sandboxes.
   - Razorpay runs in Test mode (`rzp_test_...`).
   - Shiprocket runs with sandbox credentials.
2. **PII Redaction**:
   - Structured JSON logs redact all email addresses, phone numbers, and auth tokens automatically.
3. **Automated DB Migrations**:
   - `RUN_MIGRATIONS=true` executes schema migrations automatically on app container boot.
