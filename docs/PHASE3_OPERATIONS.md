# Phase 3 operations guide

SellerPilot integrates optional live providers through explicit adapters. The application can be run without live provider credentials for development and fake-backed tests, but provider-dependent operations stay unavailable until the merchant configures credentials and completes each provider's account-side setup.

## Agent worker and persistence

The FastAPI lifespan starts the outbox processor and periodic inventory/Instagram/order-expiry tasks. Keep the database on persistent storage and run only one scheduler instance unless deployment is configured to coordinate scheduler ownership. Outbox events are persisted before the webhook returns, retried with capped exponential backoff, and exposed through application logs without logging credential values. For multiple app replicas, use PostgreSQL and a shared rate-limit store; the in-process SQLite/memory defaults are for a single instance.

## Meta, WhatsApp, and Instagram

Configure `META_APP_SECRET`, `META_WEBHOOK_VERIFY_TOKEN`, `META_ACCESS_TOKEN`, `META_WHATSAPP_PHONE_NUMBER_ID`, and `META_INSTAGRAM_PAGE_ID`. Set the Meta webhook callback to `/webhooks/meta`, subscribe the app to the relevant messaging and message-status fields, and use the matching app secret for request signature verification.

Instagram sync polls recent media and associates a product when a caption contains a hashtag matching its product ID after punctuation is removed (for example product `summer-top-101` matches `#SUMMERTOP101`). The authenticated seller action `POST /webhooks/meta/sync-media` triggers a manual sync. Set `INSTAGRAM_POLL_SECONDS` to change the periodic interval. The Instagram account and app must have the required Graph API permissions and review status.

WhatsApp replies outside the 24-hour customer-service window use the approved template configured by `WHATSAPP_APPROVED_TEMPLATE` and `WHATSAPP_TEMPLATE_LANGUAGE`. The current sender supplies one text body parameter, so configure the approved template with one text placeholder in the body. Seller WhatsApp alerts use the same template. STOP/UNSUBSCRIBE suppresses further messages until the customer opts in again.

Instagram publishing is seller-triggered only and requires an approved caption draft, a publicly reachable HTTPS image URL, and the appropriate Instagram Graph API publishing permissions. Draft image paths are local references for generation; they are not public publishing URLs.

## Razorpay

Set `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, and `RAZORPAY_WEBHOOK_SECRET`. Configure webhook events for payment success/failure and payment-link paid events at `/webhooks/razorpay`. DM orders create payment links tied to the internal order ID. Keep the payment amount and webhook signatures server-verified; do not accept amounts supplied by the customer as authoritative.

## Shiprocket

Set `SHIPROCKET_EMAIL`, `SHIPROCKET_PASSWORD`, and `SHIPROCKET_PICKUP_LOCATION`. Shipment creation and live tracking require an active Shiprocket account with pickup address and serviceable courier configuration. Persisted order status and tracking URLs remain available when a live tracking query is temporarily unavailable.

## Seller escalation email and WhatsApp

For email, set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL`, and `SELLER_ALERT_EMAIL`. Use an SMTP credential dedicated to transactional notifications. For optional WhatsApp notifications, set `SELLER_WHATSAPP_NUMBER` and configure the approved template described above. The attention queue is available in the authenticated seller workspace; its links include the conversation ID so an assigned seller can open the conversation directly.

## LLM provider and usage accounting

Gemini is the default live provider; set `GEMINI_API_KEY` and optionally `GEMINI_MODEL`. To explicitly use Anthropic, set `LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY`; `ANTHROPIC_MAX_RETRIES` controls SDK retry attempts. `COMMERCE_LLM_MODEL` and `CONTENT_LLM_MODEL` select the model per agent when they are compatible with the selected provider. LLM call records include model, elapsed time, token usage, outcome, tenant, and an estimated cost. Set `LLM_INPUT_COST_PER_MILLION` and `LLM_OUTPUT_COST_PER_MILLION` to the current provider rates for the selected models; zero means cost accounting is disabled until configured. Review and update rates as provider pricing changes.

## Production checklist

- Use a persistent PostgreSQL database and shared Redis rate limiting for multi-replica deployments.
- Set a unique seller token and tenant identity per merchant deployment; never reuse the compromised token from an old `.env` file.
- Configure public HTTPS callback URLs, CORS origins, Meta permissions, webhook subscriptions, payment/shipping accounts, SMTP, and approved WhatsApp templates.
- Verify `/health` provider readiness after configuration, then make a test conversation, order, payment callback, delivery status callback, and escalation notification using provider test modes.
