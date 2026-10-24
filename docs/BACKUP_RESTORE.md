# SellerPilot Backup, Disaster Recovery & Restoration Runbook

This document details procedures for backup, replication, verification, and disaster recovery across all SellerPilot persistence layers: **PostgreSQL**, **SQLite**, **Redis**, and **S3 Object Storage**.

---

## 1. Disaster Recovery Objectives (SLAs)

| Service Layer | RPO (Data Loss Tolerance) | RTO (Recovery Time) | Backup Frequency |
| :--- | :--- | :--- | :--- |
| **PostgreSQL Database** | **< 5 minutes** (via WAL archive) | **< 30 minutes** | Daily full + continuous WAL |
| **Redis Webhook Queue & DLQ** | **< 1 second** (via AOF) | **< 10 minutes** | Continuous AOF + hourly RDB |
| **S3 Media Storage** | **0 seconds** (versioned) | **< 15 minutes** | Cross-region replication |
| **SQLite (Dev/Edge)** | **< 24 hours** | **< 5 minutes** | Daily VACUUM INTO |

---

## 2. PostgreSQL Backup & Restoration

### A. Logical Full Backup (`pg_dump`)
Run daily using directory format with 4 parallel worker threads and gzip compression:

```bash
#!/usr/bin/env bash
set -euo pipefail

BACKUP_DIR="/var/backups/sellerpilot/postgres"
TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
TARGET_DIR="${BACKUP_DIR}/sellerpilot_prod_${TIMESTAMP}.dump"

mkdir -p "${BACKUP_DIR}"

# Run pg_dump in directory format (-Fd)
PGPASSWORD="${POSTGRES_PASSWORD}" pg_dump \
  -h localhost \
  -p 5432 \
  -U "${POSTGRES_USER}" \
  -d "${POSTGRES_DB}" \
  -Fd \
  -j 4 \
  -Z 6 \
  -f "${TARGET_DIR}"

echo "[SUCCESS] PostgreSQL backup completed: ${TARGET_DIR}"

# Encrypt backup with OpenSSL or AWS KMS before offsite upload
tar -czf - "${TARGET_DIR}" | openssl enc -aes-256-cbc -salt -pbkdf2 \
  -pass "pass:${BACKUP_ENCRYPTION_KEY}" \
  -out "${TARGET_DIR}.tar.gz.enc"

# Sync to offsite cold storage
aws s3 cp "${TARGET_DIR}.tar.gz.enc" "s3://${S3_BACKUP_BUCKET}/postgres/${TIMESTAMP}/"
```

### B. Point-In-Time Recovery (PITR) Setup
In `postgresql.conf`:
```ini
wal_level = replica
archive_mode = on
archive_command = 'aws s3 cp %p s3://${S3_BACKUP_BUCKET}/wal/%f'
archive_timeout = 300
```

### C. Restoration Procedure
To restore into a fresh database instance:
```bash
# 1. Terminate active application connections
docker compose stop app worker

# 2. Re-create empty target database
PGPASSWORD="${POSTGRES_PASSWORD}" dropdb -h localhost -U "${POSTGRES_USER}" --if-exists "${POSTGRES_DB}"
PGPASSWORD="${POSTGRES_PASSWORD}" createdb -h localhost -U "${POSTGRES_USER}" -O "${POSTGRES_USER}" "${POSTGRES_DB}"

# 3. Decrypt and unpack archive
openssl enc -d -aes-256-cbc -pbkdf2 -pass "pass:${BACKUP_ENCRYPTION_KEY}" \
  -in "sellerpilot_prod_${TIMESTAMP}.tar.gz.enc" | tar -xzf -

# 4. Restore using pg_restore
PGPASSWORD="${POSTGRES_PASSWORD}" pg_restore \
  -h localhost \
  -p 5432 \
  -U "${POSTGRES_USER}" \
  -d "${POSTGRES_DB}" \
  -Fd \
  -j 4 \
  --clean \
  --if-exists \
  "sellerpilot_prod_${TIMESTAMP}.dump"

# 5. Run sanity query
PGPASSWORD="${POSTGRES_PASSWORD}" psql -h localhost -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
  -c "SELECT count(*) FROM tenants; SELECT count(*) FROM orders;"

# 6. Restart application
docker compose up -d app worker
```

---

## 3. Redis Queue & Dead Letter Queue (DLQ) Backup & Restoration

SellerPilot uses Redis for real-time webhook queueing, delayed backoff retries, and dead-letter queues.

### A. Persistence Strategy
Configured in `compose.yaml`:
```bash
redis-server --appendonly yes --appendfsync everysec --save 900 1 --save 300 10
```
- **AOF (`appendonly.aof`)**: Logs every write command; fsynced every second.
- **RDB (`dump.rdb`)**: Point-in-time snapshot generated via `BGSAVE`.

### B. Live Snapshot Backup
```bash
# Force instantaneous RDB snapshot to disk
docker compose exec redis redis-cli BGSAVE

# Wait for background save to finish
docker compose exec redis redis-cli LASTSAVE

# Copy RDB snapshot to backup storage
docker compose cp redis:/data/dump.rdb /var/backups/sellerpilot/redis/dump_$(date +%Y%m%d_%H%M%S).rdb
```

### C. Restoration Procedure
```bash
# 1. Stop Redis and app containers
docker compose stop app worker redis

# 2. Replace data volume with snapshot
docker cp /var/backups/sellerpilot/redis/dump_latest.rdb $(docker compose ps -q redis):/data/dump.rdb

# 3. Restart Redis and verify queue counts
docker compose up -d redis
docker compose exec redis redis-cli PING
docker compose exec redis redis-cli LLEN sellerpilot:webhooks
docker compose exec redis redis-cli LLEN sellerpilot:webhooks:dlq

# 4. Resume workers
docker compose up -d app worker
```

---

## 4. SQLite Backup & Restoration (Development & Edge Deployments)

For instances using local SQLite (`sellerpilot_app.db`):

### A. Online Non-Blocking Backup
Never copy a live SQLite database with `cp` while transactions are active. Use SQLite's online vacuum backup API:
```bash
sqlite3 sellerpilot_app.db "PRAGMA wal_checkpoint(TRUNCATE);"
sqlite3 sellerpilot_app.db "VACUUM INTO '/var/backups/sellerpilot/sqlite/sellerpilot_$(date +%Y%m%d_%H%M%S).db';"
```

### B. Restoration
```bash
# 1. Stop app
systemctl stop sellerpilot.service

# 2. Swap database file
cp /var/backups/sellerpilot/sqlite/sellerpilot_latest.db sellerpilot_app.db
chmod 600 sellerpilot_app.db

# 3. Verify integrity
sqlite3 sellerpilot_app.db "PRAGMA integrity_check;"

# 4. Restart app
systemctl start sellerpilot.service
```

---

## 5. S3 Object Storage (Media Assets & Captions)

### A. Bucket Policies
1. **Versioning**: S3 bucket versioning is enabled on `S3_BUCKET` to protect against accidental deletions or overwrites.
2. **Lifecycle Rules**: Move older object versions to S3 Glacier Flexible Retrieval after 60 days.

### B. Disaster Recovery Sync
```bash
# Daily mirror to secondary backup region (e.g. ap-south-1 to eu-west-1)
aws s3 sync "s3://${S3_BUCKET}" "s3://${S3_BACKUP_BUCKET}" --delete
```

---

## 6. Disaster Recovery Verification & Drill Protocol

Execute this drill once per quarter on the staging environment:

1. **Restore Latest Production Backup to Staging**:
   - Restore latest `pg_dump` into `sellerpilot_staging`.
   - Restore latest Redis RDB into staging Redis.
2. **Execute Schema & Migration Check**:
   ```bash
   alembic upgrade head
   ```
3. **Verify API Endpoints**:
   ```bash
   curl -s http://localhost:8001/health | grep healthy
   curl -s -H "Authorization: Bearer ${METRICS_TOKEN}" http://localhost:8001/metrics | grep sellerpilot_
   ```
4. **Replay DLQ**:
   ```bash
   python scripts/replay_dlq.py --status
   ```
5. **Record Drill Outcome**:
   - Document time elapsed, RPO achieved, and sign off in compliance log.
