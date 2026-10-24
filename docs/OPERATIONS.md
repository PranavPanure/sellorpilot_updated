# Deployment and operations

## Local production-like stack

Use Docker Compose with a locally created, untracked `.env` (start from `.env.example` and set unique database credentials, Anthropic credentials, generated Fernet keys, `METRICS_TOKEN`, Meta app secrets, and tenant-provider setup). Never commit `.env`. Compose runs PostgreSQL, Redis, the web API, and one background worker. The web entrypoint upgrades Alembic migrations before serving; the worker waits for the API service's migration step and does not run migrations itself. The API process has scheduled workers disabled so every queued event is handled by one worker service.

## Railway deployment

Create a Railway project with managed PostgreSQL and Redis, then deploy this repository as two services from the same Dockerfile. Set the web service start command to the Docker default (Uvicorn); set the worker command to `python -m api.worker`. Configure the web service variables from `.env.example`, using Railway references for `DATABASE_URL` and `RATE_LIMIT_STORAGE_URI=redis://<redis-private-host>:6379/0`; set `RUN_BACKGROUND_WORKERS=false` and `RUN_MIGRATIONS=true` for web, and `RUN_BACKGROUND_WORKERS=false`, `RUN_MIGRATIONS=false` for worker. Provide the same platform and encryption secrets to both. Set a custom domain with HTTPS and the health check path `/health/ready`. Configure a monitor to alert when `/health/ready` returns anything other than 200. Readiness is intentionally strict in production and reports which integration categories remain unavailable without exposing their credentials.

Set the public Meta callback URL to `https://<your-domain>/webhooks/meta`; use `GET /webhooks/meta` verification with the configured verify token and subscribe to the supported messaging/status fields. Set Razorpay's webhook URL to `https://<your-domain>/webhooks/razorpay?tenant_id=<tenant-id>` and configure the matching webhook signing secret in that tenant's encrypted settings. Use HTTPS and verify webhook signatures in the provider consoles before enabling live traffic. Configure Meta app secret/verify token at the platform level and merchant page/phone IDs and access tokens in the tenant settings.

## Backups and restore drill

Schedule daily encrypted PostgreSQL custom-format dumps to storage outside the database host, retain at least 14 daily and 12 monthly copies, and restrict access to the backup encryption key. Example from a trusted operator shell:

```sh
umask 077
docker compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc > "sellerpilot-$(date -u +%Y%m%dT%H%M%SZ).dump"
```

For a quarterly restore drill, create an isolated disposable Postgres instance at the same major version, create an empty database and restore the dump:

```sh
createdb -h 127.0.0.1 -p 55432 -U postgres sellerpilot_restore
pg_restore --exit-on-error --no-owner --role=postgres -h 127.0.0.1 -p 55432 -d sellerpilot_restore sellerpilot-YYYYMMDDTHHMMSSZ.dump
```

Point a staging copy at the restored database, run `alembic upgrade head`, then verify tenant login, catalog, order history, and a signed test webhook. Record dump age, restore duration, and verification outcome in the incident/operations log. Delete the disposable database and local dump securely after the exercise. Never practice restore against production.

## Monitoring and incident response

- `/health` is liveness; `/health/ready` is the production readiness probe and uptime-alert target.
- `/metrics` returns Prometheus exposition only with `Authorization: Bearer $METRICS_TOKEN`; scrape it from a private network. Rotate the token if it is exposed.
- Set `SENTRY_DSN` to enable Sentry FastAPI error reporting. Default PII capture is disabled. Set sampling and retention in Sentry according to the data policy.
- JSON logs include `X-Request-ID` in responses and log records. Use that ID to correlate API errors without logging message bodies or credentials.
- Keep worker and API processes at one worker service during the initial deployment; scale only after validating outbox locking/claim semantics for concurrent consumers.

## Deployment checks

Before routing production traffic: configure Postgres, Redis, encryption keys, Anthropic, Meta, Razorpay, Shiprocket, object storage and `METRICS_TOKEN`; apply migrations; verify `/health/ready` is 200; verify `GET /webhooks/meta` challenge; send a provider-signed test webhook; check worker delivery status; run the staged load script in `load/`.
