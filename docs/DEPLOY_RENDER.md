# Deploying SellerPilot to Render

A staging deployment: reachable over HTTPS, so Telegram and Razorpay test-mode
webhooks can reach it. One web service, one Postgres, one Redis, all on free
plans. Everything here is described by [`render.yaml`](../render.yaml); this page
explains the parts Render cannot do for you.

---

## Why `APP_ENV=staging` and not `production`

This is the first thing to understand, because `production` will not boot.

`validate_production()` in [`core/config.py`](../core/config.py) refuses to start
production without **all** of these:

```
TENANT_ENCRYPTION_KEY, PII_ENCRYPTION_KEY, METRICS_TOKEN,
ANTHROPIC_API_KEY, META_APP_SECRET, META_WEBHOOK_VERIFY_TOKEN,
PLATFORM_ADMIN_TOKEN
```

On top of that, production's `/health/ready` returns **503 until every
integration is configured** - Meta, Razorpay, Shiprocket, object storage and
metrics auth included. That is the correct behaviour for a release gate, and the
wrong thing to point a container healthcheck at.

Staging needs three secrets - `TENANT_ENCRYPTION_KEY`, `PII_ENCRYPTION_KEY` and
`PLATFORM_ADMIN_TOKEN` - and keeps mocks off, real Postgres and real LLM calls.
It is what this deployment actually is.

Switch to `production` when Anthropic, Meta, Razorpay, Shiprocket, S3 and a
metrics token are all genuinely configured. Not before.

---

## Steps

### 1. Create the blueprint

Render Dashboard → **New** → **Blueprint** → pick your repository. Render reads
`render.yaml` and proposes three resources: `sellerpilot` (web),
`sellerpilot-db` (Postgres 16) and `sellerpilot-redis` (Key Value). Apply it.

A workspace gets one free Key Value instance. If you already have one, this
apply will fail until you remove it or move this one to a paid plan.

The first deploy fails. That is expected: the secrets are not set yet.

### 2. Set the secrets

Service `sellerpilot` → **Environment**. The values are in
`deploy-secrets.local.txt` in your project folder - generated locally, gitignored,
never committed.

| Variable | Where it comes from |
|---|---|
| `TENANT_ENCRYPTION_KEY` | generated for you - a Fernet key |
| `PII_ENCRYPTION_KEY` | generated for you - a Fernet key |
| `PLATFORM_ADMIN_TOKEN` | generated for you |
| `GEMINI_API_KEY` | your local `.env` |
| `TELEGRAM_BOT_TOKEN` | your local `.env` |

> **Keep both Fernet keys.** They encrypt merchant credentials and customer PII.
> Replace either one and everything encrypted with it is unreadable for good.

`DATABASE_URL` and the Redis URLs are wired by the blueprint - do not set them.

### 3. Deploy, then fill in your own URL

Trigger a deploy. When it is live you will have
`https://sellerpilot-xxxx.onrender.com`. Add two more variables with it:

```
API_BASE_URL=https://sellerpilot-xxxx.onrender.com
CORS_ORIGINS=https://sellerpilot-xxxx.onrender.com
```

Redeploy. Check `/health` - it should report `"environment": "staging"` and
`"database": "postgresql"`.

### 4. Point Telegram at it

Production runs on webhooks, not polling (`TELEGRAM_POLLING_ENABLED` is false by
default), which suits a free plan: an incoming message wakes a sleeping service,
whereas polling needs a process that never sleeps.

Sign in to the workspace and use **Connect Telegram**. It calls Telegram's
`setWebhook` with `{API_BASE_URL}/webhooks/telegram/{tenant_id}` and generates a
secret token so only Telegram can post there.

> Do step 3 first. The URL is built from `API_BASE_URL`, so connecting before
> you set it registers a `localhost` address with Telegram, which no message
> will ever reach. Fix it by setting the variable and connecting again.

### 5. Turn on payments

Workspace → **Plans & billing** → **Accept customer payments**. Paste your
Razorpay **test** keys, then add the webhook in the Razorpay dashboard:

```
https://sellerpilot-xxxx.onrender.com/orders/webhook/razorpay
```

Subscribe to `payment_link.paid`, `payment.captured` and `payment.failed`, and
put the same webhook secret in both places. From then on a customer who confirms
an order gets a UPI link in the chat, and paying it moves the order to `paid` on
its own.

---

## What the free plan costs you

- **The web service sleeps after 15 minutes idle** and takes roughly a minute to
  wake. The first Telegram message after a quiet spell is slow; the ones after it
  are not. Background loops - order expiry, the outbox, the webhook queue - only
  run while the service is awake, so an unpaid order may expire late.
- **Free Postgres expires 30 days after it is created**, then sits in a 14-day
  grace period before Render deletes it and everything in it. Fine for a demo,
  not for anything you want to keep. Diarise it, back it up, or move to a paid
  plan before the clock runs out.
- **Free Key Value is in-memory only** - a restart empties it. `core/queue.py`
  falls back to an in-process queue when Redis is unreachable, so nothing
  breaks, but a webhook still waiting to be retried is lost when the instance
  cycles. Acceptable for a demo, not for real orders.
- **No separate worker.** `RUN_BACKGROUND_WORKERS=true` runs the loops inside the
  web process. On a paid plan, split them: add a `type: worker` service running
  `python -m api.worker` and set `RUN_BACKGROUND_WORKERS=false` on the web
  service, matching how `compose.yaml` already divides them.

## If it will not start

### `value too long for type character varying(32)` during migrations

Alembic creates `alembic_version.version_num` as `VARCHAR(32)` and offers no
option to widen it. This project has a 45-character revision id, which SQLite
accepts (it ignores declared lengths) and PostgreSQL rejects. The deploy dies on
`alembic upgrade head`, before the app that would explain it ever starts.

`db.base.ensure_version_table_width()` pre-creates the table at `VARCHAR(255)`,
so Alembic reuses it instead of making a narrow one. It is called from
`alembic/env.py`, which is on the path the container actually runs
(`python -m alembic upgrade head`) as well as from `init_db()`. If this error
comes back, check that call is still there; `tests/test_migration_version_width.py`
covers it.

A failed upgrade rolls back whole, so the database is left on the previous
revision rather than half-migrated. Redeploying after the fix is enough - there
is nothing to clean up by hand.

Read the logs first - the app says what is missing rather than failing silently.

| What you see | What it means |
|---|---|
| `Staging configuration is missing required secrets: …` | one of the three secrets is unset |
| `ModuleNotFoundError: psycopg2` | a `DATABASE_URL` that bypassed the blueprint; `db/base.py` rewrites bare `postgres://` URLs, so set it from the database, not by hand |
| `Production worker requires PostgreSQL` | `DATABASE_URL` is still SQLite |
| Health check failing, logs otherwise fine | the probe is on `/health`, not `/health/ready` - check `healthCheckPath` |
