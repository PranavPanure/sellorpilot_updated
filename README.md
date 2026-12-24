# SellerPilot AI

SellerPilot AI is a category-agnostic operations platform for direct-to-consumer businesses. It brings channel conversations, catalog and inventory, product-aware social content, order status, payment verification and shipment operations into one SellerPilot workspace. The web app is a responsive SaaS-style marketing site and authenticated seller workspace; it is not built with Streamlit.

The application supports tenant-scoped merchant workspaces. Business records are filtered by the active tenant, merchant integration settings are encrypted in the database, customer identifiers are encrypted at rest, and production requires PostgreSQL. The platform owner provisions tenants through an admin-only API; customer-facing merchant onboarding and account recovery still need a product-specific flow.

## Run locally

Use **64-bit Python 3.12** on Windows for local development and deployment (check `python --version` first). Docker and CI use the same Python minor version.

### One command

`run.ps1` does the whole setup and starts the app. It creates `.venv` and installs dependencies on first run, creates `.env` from `.env.example` (generating the encryption keys and platform admin token), then serves the API and opens the workspace. Every step is skipped when already done, so it is safe to re-run, and it works from any working directory.

```powershell
.\run.ps1
```

From `cmd.exe`, Explorer or a shortcut, use the wrapper instead — it takes the same switches:

```powershell
run.cmd
```

| Switch | Effect |
|---|---|
| `-WithServices` | Also start the Redis and PostgreSQL containers |
| `-Seed` | Seed the `admin` demo tenant first |
| `-Walkthrough` | Run the scripted 6-step terminal demo instead of serving |
| `-Setup` | Bootstrap only, then exit (first-time setup and CI) |
| `-Check` | Run ruff, mypy and pytest, then exit |
| `-Port <n>` | Serve on a different port (default 8000) |
| `-NoBrowser`, `-NoReload` | Skip opening a browser; disable auto-reload |

A full demo in one line:

```powershell
.\run.ps1 -WithServices -Seed
```

Add `ANTHROPIC_API_KEY` or `GEMINI_API_KEY` to `.env` for live AI; the script reports which provider it resolved at startup. Without either, the agents fall back to deterministic output.

### Manual setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Configure platform secrets in `.env`; do not put a merchant's provider credentials there. Generate Fernet keys for `TENANT_ENCRYPTION_KEY` and `PII_ENCRYPTION_KEY` with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Provision a tenant using `POST /platform/tenants` with `X-Platform-Admin-Key`; that operation returns the tenant API key once. Pass its `tenant_id` in `X-Tenant-ID` and the key as `Authorization: Bearer ...`. Configure the tenant's encrypted provider settings through `PUT /tenant/settings`. Add products using the authenticated inventory API. See [docs/SECURITY.md](docs/SECURITY.md) for the required rotation of the previously exposed token.

```powershell
uvicorn api.main:app --reload
```

Open `http://localhost:8000`. Select **Open workspace**, then enter the deployment's seller API token. It is kept in the current browser tab and sent to the same server. `/health` reports service configuration. `/health/ready` reports whether all required production integrations are configured. API docs are available at `/docs` in development only.

### Optional: local Redis and PostgreSQL

SQLite and an in-memory webhook queue are enough for most development. For a durable queue and dead-letter queue, or to run the `postgres`-marked tests, start both services with Podman:

```powershell
.\scripts\dev_services.ps1
```

See [docs/LOCAL_SERVICES.md](docs/LOCAL_SERVICES.md) for configuration, verification, and the two PostgreSQL-only schema pitfalls SQLite hides.

## 5-minute demo

Experience SellerPilot AI end-to-end in under five minutes with a pre-configured demo store (**SellerPilot Demo Store** / `admin`), complete with a 34-product catalog, variants, multi-channel conversations, pre-seeded sales, customer DPDP consents, and an operational analytics dashboard.

The catalog is deliberately awkward. Products are ordinary — t-shirts, cables, rice, cat litter — but they span nine categories and carry the cases that break a storefront: an item at zero stock, one with a single unit left, one sitting exactly on its restock threshold, a 99,999-unit line, a free item, a one-paisa item, a ₹999,999 price, a deactivated product, a name long enough to wrap, and a non-ASCII name. A catalog of well-behaved products demos nothing, so `tests/test_analytics_and_demo.py` asserts each of these cases still exists.

### 1. One-command demo tenant setup & scripted walkthrough

Run the automated seeder with the scripted walkthrough flag:

```powershell
python scripts/seed_demo_tenant.py --walkthrough
```

Or run without pauses using `--fast`:

```powershell
python scripts/demo_walkthrough.py --fast
```

The scripted walkthrough guides you through 6 core operational moments in the terminal:
1. **Catalog & Multi-Variant Stock:** Reads all 34 products directly from the inventory provider with per-variant stock tracking, including the zero-stock, single-unit and six-figure-price rows.
2. **Inbound WhatsApp Inquiry & Sub-2s AI Reply:** Customer Aanya Mehta asks which t-shirt sizes are in stock; SellerPilot checks all six size variants and replies in ~1.2s, including the sizes that cost more.
3. **In-Chat Checkout & Conversion Attribution:** Generates a secure Razorpay checkout link and processes the simulated payment webhook, creating Order `SP-882104` and attributing ₹599 in revenue directly to the WhatsApp chat.
4. **Attention Queue Escalation & Internal AI Handoff:** Vikram Roy asks for 250 logo-printed t-shirts by a fixed date; the AI detects a bulk order needing a quote, logs an internal note for the seller, and moves the thread to the Attention Queue with reason *"Bulk order with custom printing and a fixed deadline"*.
5. **India DPDP Act 2023 Statutory Compliance:** Records customer consent, demonstrates 1-click Right-to-Erasure anonymization, and generates compliant audit trails.
6. **Real-Time Commerce Analytics Summary:** Aggregates live median response times, chat-to-order conversion rate, chat revenue, top asked products, and escalation reasons.

### 2. Explore the live web workspace

Start the server:

```powershell
uvicorn api.main:app --reload
```

Open your browser to `http://localhost:8000/#workspace` and log in with the demo merchant credentials:

| Field | Demo Value |
|---|---|
| **Tenant ID** | `admin` |
| **Owner Email** | `admin@sellerpilot.ai` |
| **Password** | `Admin@12345!` |

Key areas to explore in the workspace:
- **📈 Analytics Dashboard (`/analytics/dashboard`):** Real-time median, average, and p95 response times by channel; conversion funnel (inbound messages → active chats → checkouts → completed orders); total revenue from chat and average order value (AOV); ranked top asked products with conversion rates; and breakdown of escalation reasons with period filters (`7d`, `30d`, `all`).
- **🚨 Attention Queue (`/conversations?filter=escalated`):** Review the escalated bulk-order inquiry, view the AI note, and test a seller reply.
- **📦 Catalog & Stock (`/inventory`):** Inspect all 34 products with search and a category filter, the variant matrix (colors, sizes), and low-stock alerts. Stock reads one of three ways — in stock, restock soon, or out of stock — so an empty shelf is not filed under "running low".
- **🛡️ DPDP Privacy & Audit (`/privacy`):** Review the dynamic Section 5 multilingual consent notices, test 1-click customer data export/erasure, and inspect the tamper-evident audit log.


## Meesho payout checker

The **Payouts** screen reads the orders, payments and returns files a seller downloads from the Meesho Supplier Panel (`.xlsx` or `.csv`) and lists what looks wrong, with the file and row behind each item.

- **Likely owed:** overdue payouts, repeated return charges, and settlements lower than their own listed charges.
- **Worth checking:** RTO charges, shipping above a SKU's usual cost, and returns never delivered back. These can be correct, so they are not added to the amount owed.
- **Returns to inspect:** a countdown to the claim deadline. The 7-day default is editable; check Meesho's current policy.
- **Daily digest:** a Hinglish Telegram summary around 9 am India time. The seller links their own chat with a one-time code, because customers use the same bot.

All amounts are whole paise calculated in code; no language model is involved. Buyer details and the uploaded files are not stored. SellerPilot never files a claim or logs in to Meesho.

**Not yet verified on real files.** Column names follow public descriptions of Meesho's exports. If a real file is refused or gives a column warning, update the aliases in `agents/payouts/parser.py`.

```powershell
python scripts/payout_sample.py      # made-up reports to upload, in payout-samples/
python scripts/evaluate_payouts.py   # score the checks against planted mistakes
```

See [docs/PAYOUT_EVAL.md](docs/PAYOUT_EVAL.md) for the results and what they do not prove.

## Tenant configuration

- Merchant profile, currency, checkout URL, provider credentials and brand voice samples are stored per tenant through `/tenant/settings` and encrypted with `TENANT_ENCRYPTION_KEY`.
- Platform-level configuration such as Anthropic key, Meta app secret / webhook verification token, storage provider, and encryption keys remains in the environment.
- Products accept open-text category and product attributes; SellerPilot does not constrain the catalog to jewelry or another vertical.

### Operational scripts

```powershell
# Give a tenant an active plan and resume any conversations the quota gate paused.
python scripts/grant_full_access.py <tenant-id> --plan scale

# Rename a tenant, carrying all of its data across.
python scripts/rename_tenant.py <old-id> <new-id> --slug <new-id> --name "<Store Name>"
```

Renaming a tenant is a migration, not an `UPDATE`. `tenant_id` is a foreign key on
23 tables, SQLite cascades the child rows away when the old `tenants` row goes, and
`customer_id_hash` is an HMAC salted with the tenant id — so every stored hash is
wrong the moment the id changes, and lookups by customer stop matching. The script
reads the plaintext customer ids first, rewrites the rows with cascades off inside
one transaction, then recomputes the hashes under the new id. It also clears the
tenant's sessions, since those are bound to the old identity. **Back up the database
first.**

## Deploying

To put a staging instance on the internet - so Telegram and Razorpay webhooks can
reach it - follow [docs/DEPLOY_RENDER.md](docs/DEPLOY_RENDER.md), which uses the
[`render.yaml`](render.yaml) blueprint in this repository. Read its first section
before anything else: `APP_ENV=production` will not boot without Anthropic, Meta
and metrics secrets, so a staging deployment is the right starting point.

## Production setup

1. Set `APP_ENV=production`, `USE_MOCKS=false`, `DEBUG=false`, a production PostgreSQL URL, platform admin token and strong Fernet keys.
2. Configure Claude, Meta app-level webhook credentials, and S3/R2 in platform secrets. Configure each merchant's Meta access token, Razorpay keys and Shiprocket credentials in encrypted tenant settings.
3. Deploy behind HTTPS. Configure Meta's callback at `https://YOUR_HOST/webhooks/meta`; configure each Razorpay webhook at `https://YOUR_HOST/webhooks/razorpay?tenant_id=TENANT_ID`.
4. Set the Shiprocket pickup location and confirm customer address data is available through the connected checkout/order flow.
5. Install the pinned runtime dependencies, then confirm `/health/ready` returns HTTP 200 and complete provider sandbox transactions before switching accounts to live mode. Production readiness requires PostgreSQL, encryption, live LLM, configured tenant providers, object storage, seller auth and disabled mocks.

Migrations are managed by Alembic and run at application startup. Back up existing databases before the first upgrade. Existing single-merchant records are assigned to the `default` tenant. Configure object storage before enabling image uploads; stored images use tenant-prefixed keys and short-lived signed URLs.

Docker Compose provisions PostgreSQL and the application:

```powershell
Copy-Item .env.example .env
# Set POSTGRES_DB, POSTGRES_USER, and a long URL-safe POSTGRES_PASSWORD.
docker compose up --build -d
```

## Agent and orchestration behavior

- **Commerce agent:** Uses Claude to classify the latest customer request. Product facts, price and stock are resolved from the live catalog service. Unrelated or ambiguous requests are declined or clarified; orders are never described as placed until the order service confirms them.
- **Content agent:** Uses structured Claude output grounded in a specific catalog item, optional image, configured merchant identity and optional merchant-owned brand samples. A missing or failed live LLM request is an error in production; the app does not substitute a generated demo caption.
- **Inventory agent:** Handles low-stock events from the configured inventory service.
- **Orchestrator:** Routes message, content and inventory events to the corresponding agent. Content generation requires a product that exists in the merchant catalog; it does not substitute a sample product.
- **Human review:** Low-confidence, support and sensitive requests are marked for seller attention.

When a customer asks to order in a social conversation, SellerPilot checks product and stock, then requires the configured secure checkout or seller follow-up for the customer's delivery and payment details. An intent classification alone never creates a paid order.

## Live integrations

- **Claude:** `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL`. Use the workspace's **Test live AI** action to make an explicit connection check.
- **Meta Cloud APIs:** Keep `META_APP_SECRET` and `META_WEBHOOK_VERIFY_TOKEN` at platform level. Save each tenant's access token, WhatsApp phone-number ID, Instagram page ID and graph API version through encrypted tenant settings. Eligibility, permissions, subscriptions and message policies are controlled by Meta.
- **Razorpay:** Save each tenant's key ID, key secret and webhook secret through encrypted tenant settings. The server creates provider orders from catalog prices, verifies checkout signatures and confirms captured status.
- **Shiprocket:** Save each tenant's API email, password and pickup location through encrypted tenant settings. Use the API user credentials generated in Shiprocket's API settings, not a personal account password. The seller workspace can create a shipment for a paid order, assign an AWB, request a label, schedule pickup and refresh tracking.

Readiness checks confirm configuration only; they do not prove that external accounts have been approved or that live transactions work. Those require merchant-owned credentials and sandbox/live verification. See [docs/PHASE4_OPERATIONS.md](docs/PHASE4_OPERATIONS.md) for provisioning, migrations, privacy operations and storage setup.

## Useful endpoints

- `GET /health` and `GET /health/ready` — liveness and production configuration checks.
- `GET /inventory`, `POST /inventory/products`, `PATCH /inventory/products/{id}`, and `DELETE /inventory/products/{id}` — catalog and inventory. Product deletion archives the listing so order history remains intact. Use `PATCH /inventory/products/{id}/posted-on-instagram` to update channel posting status.
- `POST /chat/message` — ingest a website/social message into the orchestrated agent workflow.
- `GET /webhooks/meta` and `POST /webhooks/meta` — Meta webhook handshake and inbound events.
- `GET /conversations` and `POST /conversations/{id}/reply` — seller inbox and channel reply.
- `POST /content/caption` — product-grounded social caption draft.
- `POST /orders` and `POST /orders/{id}/payment/verify` — order and payment verification.
- `POST /webhooks/razorpay` — signed payment events.
- `POST /orders/{id}/fulfill`, `/label`, `/pickup`, and `GET /track` — shipment lifecycle. Fulfillment stores the tracking URL returned by Shiprocket; `/label` retries label generation after courier assignment.

The PostgreSQL atomic reservation regression test runs in CI against its PostgreSQL service. To run it locally, set `TEST_POSTGRES_URL` to a disposable PostgreSQL database using the `postgresql+psycopg` SQLAlchemy URL format before running pytest.

## Verification

Install the pinned dev toolset with `python -m pip install -r requirements-dev.txt`. The CI checks are:

```powershell
ruff check .
mypy --ignore-missing-imports core/config.py core/llm.py
python -m pytest -q
pip-audit -r requirements.txt
pre-commit run --all-files
```

Runtime and development dependency inputs live in `requirements.in` and `requirements-dev.in`; generated, pinned lock files are `requirements.txt` and `requirements-dev.txt`. Use the two lock refresh commands in `AGENTS.md` when dependency changes are reviewed.

The test suite uses offline test fixtures. Live provider calls require merchant credentials and are not made by the tests.
