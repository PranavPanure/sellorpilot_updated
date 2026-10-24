# SellerPilot Load Testing & Performance Limits

This directory contains [k6](https://k6.io/) performance and stress test suites for the SellerPilot storefront API, conversational AI endpoints, and the asynchronous Redis-backed webhook queue.

---

## 1. Documented System Performance Limits & SLAs

| Metric | Target SLA / Limit | Stress Limit (Peak) | Action on Breach |
| :--- | :--- | :--- | :--- |
| **Webhook Ingestion Latency** | **p95 < 150 ms**, p99 < 300 ms | p95 < 250 ms | Scale app replicas; Redis pipeline optimization |
| **Webhook Ingestion Throughput** | **500 req/sec** per instance | **1,200 req/sec** per instance | Rate limit via `slowapi` or Cloudflare WAF |
| **Website Chat Turnaround** | **p95 < 1,800 ms** | p95 < 3,000 ms | Circuit breaker on Anthropic Claude fallback |
| **Pending Queue Depth** | `< 5,000` jobs | `50,000` jobs | Scale worker pool; Prometheus alert triggers |
| **Dead Letter Queue (DLQ)** | **0 jobs** | `< 10` jobs | Sentry alert trigger; Admin replay required |
| **Redis Memory Allocation** | `< 128 MB` | `256 MB` max | LRU eviction on rate-limits, `noeviction` on queue |
| **Database Pool Connections** | 10 per worker / app | 50 total per replica | PostgreSQL connection pooling (PgBouncer) |

---

## 2. Load Test Scenarios

### Scenario A: Mixed Traffic (`load/chat_webhooks.js`)
Emulates realistic production operations with concurrent traffic across multiple channels:
- **`website_chat`**: Continuous customer storefront inquiries.
- **`meta_webhook`**: Inbound Meta (WhatsApp / Instagram) messages.
- **`shopify_webhook`**: Catalog product updates and variant stock changes from Shopify.
- **`woocommerce_webhook`**: Inbound product and inventory sync hooks from WooCommerce.

### Scenario B: High-Throughput Queue Stress (`load/webhook_queue_stress.js`)
Dedicated ramping arrival rate test pushing the Redis queue from 50 rps up to 1,000 rps to verify:
1. Immediate HTTP 200 acknowledgment with `{"status": "queued", "job_id": "..."}`.
2. Ingestion latency remains under 150ms at p95 under peak load.
3. Queue backpressure and worker drainage stability.

---

## 3. How to Execute Tests

### Prerequisites
1. Install `k6`:
   ```bash
   # Windows (via winget or choco)
   choco install k6
   # macOS
   brew install k6
   # Linux (Debian/Ubuntu)
   sudo apt-key adv --keyserver hkp://keyserver.ubuntu.com:80 --recv-keys C5AD17C747E3415A3642D57D77C6C491D6AC1D69
   echo "deb https://dl.k6.io/deb stable main" | sudo tee /etc/apt/sources.list.d/k6.list
   sudo apt-get update && sudo apt-get install k6
   ```

2. Boot the API and Redis services (e.g., in staging or local Docker):
   ```bash
   docker compose up -d db redis app worker
   ```

### Running Mixed Traffic Load Test
```bash
k6 run \
  -e BASE_URL="http://127.0.0.1:8000" \
  -e TENANT_ID="default" \
  -e SHOPIFY_WEBHOOK_SECRET="test_shopify_secret" \
  -e WOOCOMMERCE_WEBHOOK_SECRET="test_woo_secret" \
  -e CHAT_RPS=10 \
  -e SHOPIFY_RPS=20 \
  -e WOO_RPS=20 \
  -e DURATION="3m" \
  load/chat_webhooks.js
```

### Running Webhook Queue Stress Test
```bash
k6 run \
  -e BASE_URL="http://127.0.0.1:8000" \
  -e TENANT_ID="default" \
  -e SHOPIFY_WEBHOOK_SECRET="test_shopify_secret" \
  load/webhook_queue_stress.js
```

---

## 4. Monitoring During Load Tests

While load tests are running, monitor real-time metrics:
1. **Prometheus Metrics**:
   ```bash
   curl -s -H "Authorization: Bearer <METRICS_TOKEN>" http://localhost:8000/metrics | grep sellerpilot_
   ```
2. **Queue and DLQ Backlog**:
   ```bash
   python scripts/replay_dlq.py --status
   ```
3. **Structured Logs with PII Redaction**:
   ```bash
   docker compose logs -f app | grep -v '"level": "DEBUG"'
   ```
