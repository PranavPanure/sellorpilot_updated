import http from 'k6/http';
import { check, sleep } from 'k6';
import crypto from 'k6/crypto';

const base = __ENV.BASE_URL || 'http://127.0.0.1:8000';
const metaSecret = __ENV.META_APP_SECRET || '';
const tenantId = __ENV.TENANT_ID || 'default';
const metaPageId = __ENV.META_PAGE_ID || '';
const shopifySecret = __ENV.SHOPIFY_WEBHOOK_SECRET || 'test_shopify_secret';
const wooSecret = __ENV.WOOCOMMERCE_WEBHOOK_SECRET || 'test_woo_secret';

export const options = {
  scenarios: {
    website_chat: {
      executor: 'constant-arrival-rate',
      exec: 'chat',
      rate: Number(__ENV.CHAT_RPS || 5),
      timeUnit: '1s',
      duration: __ENV.DURATION || '2m',
      preAllocatedVUs: 5,
      maxVUs: 30,
    },
    meta_webhook: {
      executor: 'constant-arrival-rate',
      exec: 'metaWebhook',
      rate: Number(__ENV.WEBHOOK_RPS || 10),
      timeUnit: '1s',
      duration: __ENV.DURATION || '2m',
      preAllocatedVUs: 5,
      maxVUs: 30,
    },
    shopify_webhook: {
      executor: 'constant-arrival-rate',
      exec: 'shopifyWebhook',
      rate: Number(__ENV.SHOPIFY_RPS || 15),
      timeUnit: '1s',
      duration: __ENV.DURATION || '2m',
      preAllocatedVUs: 5,
      maxVUs: 30,
    },
    woocommerce_webhook: {
      executor: 'constant-arrival-rate',
      exec: 'wooWebhook',
      rate: Number(__ENV.WOO_RPS || 15),
      timeUnit: '1s',
      duration: __ENV.DURATION || '2m',
      preAllocatedVUs: 5,
      maxVUs: 30,
    },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    // Fast webhook returns immediately from Redis queue: p95 < 200ms
    'http_req_duration{scenario:shopify_webhook}': ['p(95)<200', 'p(99)<400'],
    'http_req_duration{scenario:woocommerce_webhook}': ['p(95)<200', 'p(99)<400'],
    'http_req_duration{scenario:meta_webhook}': ['p(95)<200', 'p(99)<400'],
    // Conversational AI latency: p95 < 2000ms
    'http_req_duration{scenario:website_chat}': ['p(95)<2000'],
  },
};

export function chat() {
  const body = JSON.stringify({
    message_id: `k6-${__VU}-${__ITER}-${Date.now()}`,
    customer_id: `web-${'a'.repeat(36)}${__VU}`,
    channel: 'website',
    text: 'What is available in the catalog?',
  });
  const response = http.post(`${base}/chat/message`, body, {
    headers: { 'Content-Type': 'application/json', 'X-Tenant-ID': tenantId },
  });
  check(response, {
    'chat accepted or safely rate limited': (r) => [200, 429].includes(r.status),
  });
  sleep(0.1);
}

export function metaWebhook() {
  if (!metaSecret || !metaPageId) {
    // If credentials are not set, verify public health check instead of stalling
    const res = http.get(`${base}/health`);
    check(res, { 'health ok': (r) => r.status === 200 });
    return;
  }
  const body = JSON.stringify({ object: 'instagram', entry: [{ id: metaPageId, messaging: [] }] });
  const signature = crypto.hmac('sha256', metaSecret, body, 'hex');
  const response = http.post(`${base}/webhooks/meta`, body, {
    headers: {
      'Content-Type': 'application/json',
      'X-Tenant-ID': tenantId,
      'X-Hub-Signature-256': `sha256=${signature}`,
    },
  });
  check(response, {
    'Meta webhook acknowledged 200': (r) => r.status === 200,
  });
  sleep(0.05);
}

export function shopifyWebhook() {
  const body = JSON.stringify({
    id: 998800100 + (__ITER % 500),
    title: `Product Load Test ${__ITER}`,
    variants: [{ id: 887700100 + (__ITER % 500), inventory_quantity: 10, price: '499.00' }],
  });
  const signature = crypto.hmac('sha256', shopifySecret, body, 'base64');
  const response = http.post(`${base}/webhooks/shopify/${tenantId}`, body, {
    headers: {
      'Content-Type': 'application/json',
      'X-Shopify-Hmac-Sha256': signature,
      'X-Shopify-Topic': 'products/update',
      'X-Shopify-Webhook-Id': `shopify-load-${__VU}-${__ITER}-${Date.now()}`,
    },
  });
  check(response, {
    'Shopify webhook queued 200 immediately': (r) => r.status === 200,
    'Shopify response contains queued or already_processed': (r) => {
      try {
        const j = r.json();
        return j.status === 'queued' || j.status === 'already_processed';
      } catch (e) {
        return false;
      }
    },
  });
  sleep(0.05);
}

export function wooWebhook() {
  const body = JSON.stringify({
    id: 554400100 + (__ITER % 500),
    name: `Woo Item Load Test ${__ITER}`,
    stock_quantity: 15,
    price: '999.00',
  });
  const signature = crypto.hmac('sha256', wooSecret, body, 'base64');
  const response = http.post(`${base}/webhooks/woocommerce/${tenantId}`, body, {
    headers: {
      'Content-Type': 'application/json',
      'X-WC-Webhook-Signature': signature,
      'X-WC-Webhook-Topic': 'product.updated',
      'X-WC-Webhook-ID': `wc-load-${__VU}-${__ITER}-${Date.now()}`,
    },
  });
  check(response, {
    'WooCommerce webhook queued 200 immediately': (r) => r.status === 200,
    'WooCommerce response contains queued or already_processed': (r) => {
      try {
        const j = r.json();
        return j.status === 'queued' || j.status === 'already_processed';
      } catch (e) {
        return false;
      }
    },
  });
  sleep(0.05);
}
