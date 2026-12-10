# Telegram Channel Integration

SellerPilot AI supports multi-tenant Telegram Bot channels, giving D2C merchants conversational shopping, catalog browsing, interactive inline buttons, and seller inbox takeover directly in Telegram.

---

## Connect Telegram in 5 minutes

Setting up your Telegram store bot takes less than five minutes and requires no server configuration.

### Step 1: Create your bot with BotFather
1. Open Telegram and search for [`@BotFather`](https://t.me/BotFather).
2. Send `/newbot`.
3. Enter a friendly display name for your store bot (e.g. `Lumina Jewelry Store`).
4. Enter a unique username ending in `bot` (e.g. `LuminaJewelryBot`).
5. BotFather will provide an HTTP API token formatted like `123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ`.

### Step 2: Connect the bot to your SellerPilot workspace
Send an authenticated request to your SellerPilot API:

```bash
curl -X POST "https://your-domain.com/channels/telegram/connect" \
  -H "Authorization: Bearer <your_seller_token>" \
  -H "X-Tenant-ID: <your_store_id>" \
  -H "Content-Type: application/json" \
  -d '{"bot_token": "123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ"}'
```

What SellerPilot does automatically:
- Validates the token against Telegram's `getMe` API.
- Generates a cryptographically random, per-tenant webhook `secret_token`.
- Automatically calls `setWebhook` on Telegram pointing to `https://your-domain.com/webhooks/telegram/<your_store_id>`.
- Stores the bot token encrypted at rest in your tenant configuration. Raw tokens are **never logged**.

### Step 3: Deep link directly to catalog products
You can link customers directly to specific products in your catalog using Telegram deep links:

```text
https://t.me/LuminaJewelryBot?start=prod-101
```

When a customer taps this link:
- The bot opens immediately with verified product information (price, description, live stock).
- Inline keyboard buttons are generated for available sizes (e.g. `[Size 7]`, `[Size 8]`), `[Confirm order]`, and `[Talk to a person]`.

### Step 4: Interactive inline button shopping
- Button presses (`callback_query`) are processed as structured state updates, skipping LLM latency and hallucination.
- Size selections update the customer's cart state and ask for order confirmation.
- Tapping **Confirm order** advances to the checkout flow to collect delivery details.
- Tapping **Talk to a person** escalates the conversation immediately and alerts the seller.

### The customer menu

Customers do not have to type. The bot carries the two menus Telegram users expect.

**The ☰ command menu**, registered with `setMyCommands` when the bot is connected (and
again when the polling worker starts, for bots configured by token alone):

| Command | Opens |
| --- | --- |
| `/start`, `/menu` | Main menu |
| `/catalog` | Browse products |
| `/stock` | Check what is in stock |
| `/orders` | Track my order |
| `/support` | Talk to a person |
| `/help` | How to use the bot |

If a bot was connected before the menu existed, publish it without reconnecting:

```bash
curl -X POST "https://your-domain.com/channels/telegram/commands/refresh" \
  -H "Authorization: Bearer <your_seller_token>" \
  -H "X-Tenant-ID: <your_store_id>"
```

**Inline menu screens.** `/start` now opens the main menu: Browse products, Check stock,
Track my order, Talk to a person, Help. Every screen is built from the tenant's own
catalog, inventory and orders, so the bot can only offer what the seller actually sells,
and every screen carries a way back. Tapping a piece shows its price, material, stock
level and sizes with an **Order this** button; a sold-out piece offers to ask about
restocking instead. Typed commands and tapped buttons run the same code, so `/stock` and
the Check stock button land on the same screen - neither calls the language model.

### Step 5: Shared seller inbox takeover
- Escalated conversations appear instantly in the SellerPilot Attention Queue with SLA timers.
- The seller can toggle **Take Over** to pause automated bot replies, add internal notes, and write replies.
- Seller replies sent from the inbox are delivered directly to the customer through the same Telegram bot.

---

## Local development: long polling instead of a webhook

Telegram offers two mutually exclusive inbound transports, and SellerPilot implements
both:

| | `setWebhook` | `getUpdates` long polling |
|---|---|---|
| Used for | Production | Local development |
| Needs a public HTTPS URL | Yes (ngrok or similar locally) | No |
| Entry point | `POST /webhooks/telegram/<tenant_id>` | `api/telegram_worker.py` |
| Enabled by | `POST /channels/telegram/connect` | `TELEGRAM_POLLING_ENABLED=true` |

Telegram refuses `getUpdates` with HTTP 409 while a webhook is registered for the same
bot, so only one transport can be active at a time. The worker reports that conflict
explicitly rather than retrying in a tight loop.

Both transports converge on `process_telegram_update()` in `api/routes_telegram.py`,
which owns deduplication, group-chat rejection, `/start` deep links, button callbacks
and orchestrator dispatch. Reply generation and persistence are not duplicated per
transport, so behaviour is identical whichever one is active.

### Run it locally

1. Put your BotFather token in `.env` (gitignored; never commit it):

   ```ini
   TELEGRAM_BOT_TOKEN=<your token from @BotFather>
   TELEGRAM_POLLING_ENABLED=true
   ```

   In development the token is read through `tenant_setting("TELEGRAM_BOT_TOKEN")`, so a
   token stored encrypted for the tenant still wins; this env var is only the fallback.
   In production the env fallback is disabled and the per-tenant encrypted value is the
   only source.

2. Make sure no webhook is registered for the bot, or polling will 409:

   ```bash
   curl -X POST "https://api.telegram.org/bot<token>/deleteWebhook"
   ```

3. Start the API. The worker logs `Telegram polling worker started for tenant <id>`:

   ```bash
   ./.venv/Scripts/python.exe -m uvicorn api.main:app --reload
   ```

4. Message your bot in Telegram. The thread appears in the Conversations tab with a
   Telegram glyph, and the generated reply is delivered back to the same chat.

### Operational notes

- **Which tenant receives polled messages.** Polling is a single-bot development
  transport, so updates are delivered into `TELEGRAM_POLL_TENANT_ID`, defaulting to
  `TENANT_ID`. Multi-tenant deployments use the webhook, which carries the tenant in
  its path.
- **Offset handling.** The polling offset is held in memory, so a restart can refetch
  updates Telegram has not yet expired. That is safe: `process_telegram_update`
  deduplicates on `telegram:<tenant_id>:<update_id>` in the webhook outbox, so a
  replay neither stores the message twice nor sends a second reply.
- **A failing update does not wedge the loop.** The offset advances past an update that
  raises, the failure is logged, and deduplication keeps any later replay idempotent.
- **A slow turn shows "typing...".** `_typing_while_working` refreshes Telegram's
  typing indicator every four seconds (for at most a minute) while a reply is being
  worked out, because the indicator expires after about five seconds and a silent
  thirty-second turn reads as a dead bot - customers re-tap the same button. It runs
  on a daemon thread, never raises, and is switched off in tests with
  `TELEGRAM_TYPING_INDICATOR=false`.
- **The model call is capped.** `GEMINI_TIMEOUT_SECONDS` (8) and `GEMINI_MAX_ATTEMPTS`
  (2) bound how long a customer waits on Gemini. A throttled model answering HTTP 503
  used to occupy the SDK's default retry ladder for about thirty-five seconds before
  the agent's deterministic routing could answer at all.
- **`USE_MOCKS` does not gate this path.** That flag selects deterministic LLM and
  inventory stand-ins; it says nothing about channel transport. Polling is gated by
  `TELEGRAM_POLLING_ENABLED` alone, which is off by default, so the test suite and
  production never poll. Tests exercise the worker by injecting a mock HTTP transport
  rather than by setting a flag.

---

## Security & Architecture Guardrails

1. **Per-Tenant Webhook Authentication**:
   - Every incoming update must include the `X-Telegram-Bot-Api-Secret-Token` matching the tenant's stored random secret token.
2. **Atomic Idempotency & Deduplication**:
   - Updates are deduplicated using `telegram:<tenant_id>:<update_id>` in `WebhookOutboxORM`, preventing duplicate processing on retries.
3. **Private Chat Enforcement**:
   - Messages from groups, supergroups, and channels are ignored; only direct 1-on-1 private customer chats are accepted.
4. **Outbound 4096-Character Chunking**:
   - Long messages exceeding Telegram's 4096-character limit are split cleanly on paragraph and sentence boundaries.
5. **Rate Limiting with Backoff**:
   - Outbound requests honor Telegram's 429 `retry_after` parameters with exponential backoff.
6. **Encrypted Customer IDs**:
   - The Telegram `chat_id` is treated as PII and encrypted in SQLite/Postgres using `EncryptedPII`.
7. **Bot Token Redaction in Logs**:
   - `core/logging_redactor.py` masks `<bot_id>:<secret>` tokens for bot ids of 8-12
     digits, and also inside `https://api.telegram.org/bot<token>/...` URLs, which is
     the form that leaks when httpx raises an error carrying the request URL.
