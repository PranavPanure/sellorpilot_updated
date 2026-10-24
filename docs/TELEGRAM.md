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

### Step 5: Shared seller inbox takeover
- Escalated conversations appear instantly in the SellerPilot Attention Queue with SLA timers.
- The seller can toggle **Take Over** to pause automated bot replies, add internal notes, and write replies.
- Seller replies sent from the inbox are delivered directly to the customer through the same Telegram bot.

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
