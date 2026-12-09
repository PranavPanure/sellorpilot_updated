# Local Redis and PostgreSQL

Local development runs on SQLite with an in-memory webhook queue, which is enough for
most work. Two things need real services:

- **Redis** — a durable webhook queue and dead-letter queue. Without it `core/queue.py`
  silently falls back to an in-memory queue, so DLQ entries do not survive a restart.
- **PostgreSQL** — the `postgres`-marked tests, and any check of the production schema
  path. SQLite does not enforce `VARCHAR` length or boolean column types, so it hides
  schema bugs that only appear on PostgreSQL.

This project uses [Podman](https://podman.io/) rather than Docker Desktop. Podman is
rootless, needs no background service on Windows beyond its WSL machine, and the CLI is
command-compatible with `docker`.

## Start the services

`scripts/dev_services.ps1` does everything in this section. It is idempotent: it starts
the Podman machine if needed, creates the containers on first run and starts them
afterwards, waits until both answer, creates the test database, and fills in any missing
`.env` settings. A generated PostgreSQL password goes into `.env` and is never printed.

```powershell
.\scripts\dev_services.ps1
```

```powershell
.\scripts\dev_services.ps1 -Action status
```

```powershell
.\scripts\dev_services.ps1 -Action stop
```

`-Action reset` removes both containers *and* their volumes, discarding all local Redis
and PostgreSQL data, then rebuilds from empty. It prompts unless you pass `-Force`.

The rest of this document covers the manual equivalents, which are worth knowing when
the script reports something unexpected.

### Manual equivalents

```powershell
podman machine start
```

```powershell
podman run -d --name sellerpilot-redis -p 6379:6379 -v sellerpilot-redis:/data docker.io/library/redis:7.4-alpine redis-server --appendonly yes
```

```powershell
podman run -d --name sellerpilot-postgres -p 5432:5432 -e POSTGRES_DB=sellerpilot -e POSTGRES_USER=sellerpilot -e POSTGRES_PASSWORD=<your-password> -v sellerpilot-postgres:/var/lib/postgresql/data docker.io/library/postgres:16-alpine
```

Image versions match `compose.yaml`. Note that the compose `db` and `redis` services do
**not** publish ports to the host, because the app runs inside the compose network
there; the commands above publish them so a host-side `uvicorn` can connect.

Create the database used by the `postgres`-marked tests:

```powershell
podman exec sellerpilot-postgres createdb -U sellerpilot sellerpilot_test
```

## Configure

`.env` needs these (the password must match the container):

```
REDIS_URL=redis://localhost:6379/0
POSTGRES_DB=sellerpilot
POSTGRES_USER=sellerpilot
POSTGRES_PASSWORD=<your-password>
TEST_POSTGRES_URL=postgresql+psycopg://sellerpilot:<your-password>@localhost:5432/sellerpilot_test
```

`REDIS_URL` is read by `core/config.py`; `TEST_POSTGRES_URL` is read from the
environment by the tests themselves, so export it when running them.

## Verify

```powershell
podman exec sellerpilot-redis redis-cli ping
```

```powershell
podman exec sellerpilot-postgres pg_isready -U sellerpilot -d sellerpilot
```

Run the PostgreSQL regression tests (skipped unless `TEST_POSTGRES_URL` is set). They
are slow — roughly 10 minutes for three tests, because each builds a full schema:

```powershell
$env:TEST_POSTGRES_URL = (Select-String -Path .env -Pattern '^TEST_POSTGRES_URL=').Line.Split('=',2)[1]; .venv\Scripts\python.exe -m pytest -q -m postgres
```

To check the production schema path end to end, migrate a throwaway database:

```powershell
podman exec sellerpilot-postgres createdb -U sellerpilot sellerpilot_fresh
```

Then point `DATABASE_URL` at `sellerpilot_fresh` and call `db.base.init_db()`. It should
reach revision `0007_product_variants_and_ecommerce_providers` and create 26 tables.

## Stop and clean up

Prefer `.\scripts\dev_services.ps1 -Action stop`. The manual equivalent:

```powershell
podman stop sellerpilot-redis sellerpilot-postgres
```

Named volumes keep the data. To discard it completely (same as `-Action reset`):

```powershell
podman rm -f sellerpilot-redis sellerpilot-postgres; podman volume rm sellerpilot-redis sellerpilot-postgres
```

Containers do not survive a host reboot until the Podman machine is started again, so
re-run the script after restarting Windows.

## Two PostgreSQL-only bugs this setup exposed

Both were invisible under SQLite and are now fixed; keep them in mind when adding
columns or migrations.

1. **Boolean columns with integer server defaults.** `server_default=text("0")` on a
   `Boolean` is a SQLite-ism — PostgreSQL rejects it with `DatatypeMismatch`, so
   `Base.metadata.create_all()` fails. Use `sa.false()` / `sa.true()`, which render
   correctly on both. Affected `db/billing_models.py` and `db/conversation_models.py`.
2. **Revision ids longer than 32 characters.** Alembic hardcodes
   `alembic_version.version_num` as `VARCHAR(32)` in
   `alembic/ddl/impl.py::version_table_impl`, and no `context.configure()` option
   overrides it. PostgreSQL enforces the limit, so revision
   `0007_product_variants_and_ecommerce_providers` (45 chars) aborted the upgrade.
   `db.base.ensure_version_table_width()` now pre-creates the table at `VARCHAR(255)`
   before `command.upgrade()`, so existing revision ids stay valid. Prefer short
   revision ids regardless.
