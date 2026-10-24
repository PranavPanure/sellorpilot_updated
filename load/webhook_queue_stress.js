import http from 'k6/http';
import { check, sleep } from 'k6';
import crypto from 'k6/crypto';

// Target base URL
const base = __ENV.BASE_URL || 'http://127.0.0.1:8000';
const tenantId = __ENV.TENANT_ID || 'default';
const shopifySecret = __ENV.SHOPIFY_WEBHOOK_SECRET || 'test_shopify_secret';

export const options = {
  scenarios: {
    // High-concurrency spike and sustained burst to stress test Redis webhook queue
    queue_stress_ramp: {
      executor: 'ramping-arrival-rate',
      startRate: 50,
      timeUnit: '1s',
      preAllocatedVUs: 50,
      maxVUs: 300,
      stages: [
        { duration: '30s', target: 200 }, // Warm-up to 200 rps
        { duration: '1m', target: 500 },  // Burst to 500 rps
        { duration: '30s', target: 1000 }, // Peak stress at 1,000 rps
        { duration: '30s', target: 50 },   // Recovery ramp down
      ],
    },
  },
  thresholds: {
    // Failure rate must be under 0.5%
    http_req_failed: ['rate<0.005'],
    // 95% of webhook queue ingestions must return HTTP 200 in less than 150ms
    http_req_duration: ['p(95)<150', 'p(99)<300'],
  },
};

export default function () {
  const iterId = `${__VU}-${__ITER}-${Date.now()}`;
  const body = JSON.stringify({
    id: 1000000000 + (__ITER % 2000),
    title: `Stress Test Variant ${iterId}`,
    variants: [
      {
        id: 2000000000 + (__ITER % 2000),
        price: '1299.00',
        inventory_quantity: 42,
      },
    ],
  });

  const signature = crypto.hmac('sha256', shopifySecret, body, 'base64');
  const headers = {
    'Content-Type': 'application/json',
    'X-Shopify-Hmac-Sha256': signature,
    'X-Shopify-Topic': 'products/update',
    'X-Shopify-Webhook-Id': `stress-${iterId}`,
    'X-Request-Id': `k6-stress-${iterId}`,
  };

  const res = http.post(`${base}/webhooks/shopify/${tenantId}`, body, { headers });

  check(res, {
    'status is 200': (r) => r.status === 200,
    'response status is queued': (r) => {
      try {
        const data = r.json();
        return data.status === 'queued';
      } catch (err) {
        return false;
      }
    },
    'response returns job_id': (r) => {
      try {
        const data = r.json();
        return typeof data.job_id === 'string' && data.job_id.length > 0;
      } catch (err) {
        return false;
      }
    },
  });
}
