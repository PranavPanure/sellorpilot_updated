# Performance testing

The repository includes a k6 workload at `load/chat_webhooks.js` for the public website chat and signed Meta webhook intake. Run it only against an isolated staging deployment with a test tenant, a staging `META_APP_SECRET`, `USE_MOCKS=true` where supported, a separate database, and no real customer messaging credentials. It creates test chat messages and writes webhook outbox records. Start low and increase rates gradually.

```sh
BASE_URL=https://staging.example.com TENANT_ID=load-test META_PAGE_ID="$META_PAGE_ID" META_APP_SECRET="$META_APP_SECRET" \
  CHAT_RPS=2 WEBHOOK_RPS=1 DURATION=2m k6 run load/chat_webhooks.js
```

Expected acceptance thresholds in the script: under 2% request failures and chat/webhook request p95 under 1.5 seconds. HTTP 429 is treated as a controlled response for chat rate limits; webhook requests must be acknowledged with 200. Monitor PostgreSQL, Redis, worker backlog, and API CPU/memory during the run. Do not use the production database or real Meta send credentials.

## Results

No representative staging endpoint or k6 binary was available in this workspace, so no throughput or latency measurements are claimed. Run the command against the deployed staging environment and append date, deployment revision, test duration/rates, k6 summary, worker backlog, and resource limits below before publishing a performance claim.

| Date | Revision | Chat rate | Webhook rate | Duration | p95 | Failure rate | Notes |
|---|---|---:|---:|---:|---:|---:|---|
| Not run | — | — | — | — | — | — | Requires isolated staging and k6 |

