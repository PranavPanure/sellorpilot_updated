"""Redis-backed asynchronous webhook queue with backoff retries, dead-letter queue (DLQ), and in-memory fallback."""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from core.config import settings
from core.metrics import metrics_collector

logger = logging.getLogger("sellerpilot.queue")


class RedisQueueUnavailableError(RuntimeError):
    """Raised when a shared queue is required but Redis is unavailable."""


@dataclass
class WebhookJob:
    """Represents a webhook processing job in the queue or DLQ."""

    job_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    event_type: str = "webhook"
    tenant_id: str = "default"
    payload: Any = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    attempts: int = 0
    max_retries: int = 3
    created_at: str = field(
        default_factory=lambda: (
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        )
    )
    available_at: float = field(default_factory=time.time)
    request_id: str = ""
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WebhookJob:
        return cls(
            job_id=data.get("job_id") or uuid.uuid4().hex,
            event_type=data.get("event_type", "webhook"),
            tenant_id=data.get("tenant_id", "default"),
            payload=data.get("payload", {}),
            headers=data.get("headers", {}),
            attempts=int(data.get("attempts", 0)),
            max_retries=int(data.get("max_retries", 3)),
            created_at=data.get("created_at") or datetime.now(timezone.utc).isoformat(),
            available_at=float(data.get("available_at", time.time())),
            request_id=data.get("request_id", ""),
            last_error=data.get("last_error"),
        )

    @classmethod
    def from_json(cls, raw: str) -> WebhookJob:
        return cls.from_dict(json.loads(raw))


class RedisWebhookQueue:
    """Production Redis queue with transparent in-memory fallback for offline/test environments."""

    def __init__(self) -> None:
        self.queue_key = settings.WEBHOOK_QUEUE_KEY
        self.delayed_key = f"{settings.WEBHOOK_QUEUE_KEY}:delayed"
        self.dlq_key = settings.WEBHOOK_DLQ_KEY
        self.dlq_index_key = f"{settings.WEBHOOK_DLQ_KEY}:jobs"

        self._redis = None
        self._redis_checked = False
        self._use_redis = False

        # In-memory fallbacks when Redis is not reachable or running in mock mode
        self._mem_queue: list[str] = []
        self._mem_delayed: list[tuple[float, str]] = []
        self._mem_dlq: dict[str, str] = {}
        self._memory_warning_logged = False

    def _memory_fallback(self, operation: str, exc: Exception | None = None) -> None:
        if settings.APP_ENV in {"production", "staging"}:
            raise RedisQueueUnavailableError(
                f"Redis is required to {operation} in {settings.APP_ENV}; in-memory jobs are not shared with workers."
            ) from exc
        if settings.APP_ENV == "development" and not self._memory_warning_logged:
            logger.warning(
                "Using the in-memory webhook queue; a separate worker process will not see these jobs."
            )
            self._memory_warning_logged = True

    def _get_redis(self):
        if self._redis_checked:
            return self._redis if self._use_redis else None

        self._redis_checked = True
        if settings.APP_ENV == "test" or (
            settings.USE_MOCKS and settings.APP_ENV not in {"production", "staging"}
        ):
            self._use_redis = False
            self._memory_fallback("use the webhook queue")
            return None

        try:
            import redis

            client = redis.Redis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=1.0,
                socket_timeout=1.0,
            )
            client.ping()
            self._redis = client
            self._use_redis = True
            logger.info("Connected to Redis webhook queue at %s", settings.REDIS_URL)
            return self._redis
        except Exception as exc:
            self._memory_fallback("connect to the webhook queue", exc)
            logger.warning("Redis is not available; using the in-memory webhook queue.")
            self._use_redis = False
            self._redis = None
            return None

    def reset_for_tests(self) -> None:
        """Clear memory structures for testing."""
        self._mem_queue.clear()
        self._mem_delayed.clear()
        self._mem_dlq.clear()
        metrics_collector.set_queue_depth(0)
        metrics_collector.set_dlq_depth(0)

    def enqueue(self, job: WebhookJob) -> str:
        """Enqueue a webhook job onto the main queue."""
        r = self._get_redis()
        serialized = job.to_json()

        if r:
            try:
                r.lpush(self.queue_key, serialized)
                depth = r.llen(self.queue_key)
                metrics_collector.set_queue_depth(depth)
                return job.job_id
            except Exception as exc:
                self._memory_fallback("enqueue a webhook job", exc)
                logger.warning("Redis enqueue failed; using in-memory queue: %s", exc)

        # In-memory fallback
        self._memory_fallback("enqueue a webhook job")
        self._mem_queue.insert(0, serialized)
        metrics_collector.set_queue_depth(len(self._mem_queue))
        return job.job_id

    def dequeue(self, timeout: float = 0.5) -> WebhookJob | None:
        """Dequeue the next available job, promoting ready delayed retry jobs first."""
        now = time.time()
        r = self._get_redis()

        if r:
            try:
                # 1. Promote eligible delayed retry jobs from ZSET to main LIST
                delayed_jobs = r.zrangebyscore(self.delayed_key, "-inf", now)
                if delayed_jobs:
                    pipe = r.pipeline()
                    for job_str in delayed_jobs:
                        pipe.zrem(self.delayed_key, job_str)
                        pipe.lpush(self.queue_key, job_str)
                    pipe.execute()

                # 2. Pop from main queue
                res = r.rpop(self.queue_key)
                if res:
                    metrics_collector.set_queue_depth(r.llen(self.queue_key))
                    return WebhookJob.from_json(res)
                return None
            except Exception as exc:
                self._memory_fallback("dequeue a webhook job", exc)
                logger.warning("Redis dequeue failed; checking in-memory queue: %s", exc)

        # In-memory handling: promote delayed jobs
        self._memory_fallback("dequeue a webhook job")
        ready_delayed = [item for item in self._mem_delayed if item[0] <= now]
        for item in ready_delayed:
            self._mem_delayed.remove(item)
            self._mem_queue.insert(0, item[1])

        if self._mem_queue:
            job_str = self._mem_queue.pop()
            metrics_collector.set_queue_depth(len(self._mem_queue))
            return WebhookJob.from_json(job_str)

        return None

    def retry(self, job: WebhookJob, error: str) -> bool:
        """Retry a failed job with exponential backoff or send to Dead Letter Queue (DLQ)."""
        job.attempts += 1
        job.last_error = error

        max_retries = job.max_retries or settings.WEBHOOK_MAX_RETRIES
        if job.attempts < max_retries:
            # Exponential backoff: 2s, 4s, 8s, 16s... capped at 300s
            delay = min(300, 2**job.attempts)
            job.available_at = time.time() + delay
            serialized = job.to_json()

            r = self._get_redis()
            if r:
                try:
                    r.zadd(self.delayed_key, {serialized: job.available_at})
                    metrics_collector.record_queue_retry(job.event_type)
                    logger.warning(
                        "Webhook job %s (type=%s) retry #%d scheduled in %ds: %s",
                        job.job_id,
                        job.event_type,
                        job.attempts,
                        delay,
                        error,
                    )
                    return True
                except Exception as exc:
                    self._memory_fallback("schedule a webhook retry", exc)
                    logger.warning("Redis delayed retry failed; using in-memory queue: %s", exc)

            self._memory_fallback("schedule a webhook retry")
            self._mem_delayed.append((job.available_at, serialized))
            metrics_collector.record_queue_retry(job.event_type)
            logger.warning(
                "Webhook job %s (type=%s) retry #%d scheduled in-memory in %ds: %s",
                job.job_id,
                job.event_type,
                job.attempts,
                delay,
                error,
            )
            return True

        # Retries exhausted -> Move to Dead Letter Queue (DLQ)
        return self._send_to_dlq(job)

    def _send_to_dlq(self, job: WebhookJob) -> bool:
        """Persist exhausted job to DLQ and trigger alert."""
        serialized = job.to_json()
        metrics_collector.record_webhook_failure(job.event_type)
        metrics_collector.record_dlq_exhausted(job.event_type)

        r = self._get_redis()
        dlq_depth = 0
        if r:
            try:
                pipe = r.pipeline()
                pipe.lpush(self.dlq_key, job.job_id)
                pipe.hset(self.dlq_index_key, job.job_id, serialized)
                pipe.llen(self.dlq_key)
                results = pipe.execute()
                dlq_depth = results[-1]
                metrics_collector.set_dlq_depth(dlq_depth)
            except Exception as exc:
                self._memory_fallback("store a dead-lettered job", exc)
                logger.warning("Redis DLQ store failed; using in-memory DLQ: %s", exc)
                self._mem_dlq[job.job_id] = serialized
                dlq_depth = len(self._mem_dlq)
                metrics_collector.set_dlq_depth(dlq_depth)
        else:
            self._memory_fallback("store a dead-lettered job")
            self._mem_dlq[job.job_id] = serialized
            dlq_depth = len(self._mem_dlq)
            metrics_collector.set_dlq_depth(dlq_depth)

        logger.error(
            "WEBHOOK_DLQ_EXHAUSTED: Job %s (event=%s, tenant=%s) moved to DLQ after %d attempts. Error: %s",
            job.job_id,
            job.event_type,
            job.tenant_id,
            job.attempts,
            job.last_error,
        )

        # Trigger Sentry alert if configured
        self._notify_sentry_dlq_exhausted(job)
        return False

    def _notify_sentry_dlq_exhausted(self, job: WebhookJob) -> None:
        """Capture dead-lettered job in Sentry with tags for alerts."""
        try:
            import sentry_sdk

            if getattr(sentry_sdk, "is_initialized", lambda: False)():
                scope_fn = getattr(sentry_sdk, "new_scope", getattr(sentry_sdk, "push_scope", None))
                if scope_fn:
                    with scope_fn() as scope:
                        scope.set_tag("alert_type", "dlq_exhausted")
                        scope.set_tag("event_type", job.event_type)
                        scope.set_tag("tenant_id", job.tenant_id)
                        scope.set_tag("job_id", job.job_id)
                        if job.request_id:
                            scope.set_tag("request_id", job.request_id)
                        scope.set_extra("attempts", job.attempts)
                        scope.set_extra("last_error", job.last_error)
                        sentry_sdk.capture_message(
                            f"Webhook job {job.job_id} exhausted retries and moved to DLQ: {job.last_error}",
                            level="error",
                        )
        except Exception:
            pass

    def list_dlq(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        """List dead-lettered jobs with pagination."""
        r = self._get_redis()
        if r:
            try:
                job_ids = r.lrange(self.dlq_key, offset, offset + limit - 1)
                if not job_ids:
                    return []
                raw_jobs = r.hmget(self.dlq_index_key, job_ids)
                results = []
                for j_str in raw_jobs:
                    if j_str:
                        results.append(json.loads(j_str))
                return results
            except Exception as exc:
                self._memory_fallback("list dead-lettered jobs", exc)
                logger.warning("Redis list_dlq failed; using in-memory: %s", exc)

        self._memory_fallback("list dead-lettered jobs")
        all_jobs = [json.loads(v) for v in self._mem_dlq.values()]
        return all_jobs[offset : offset + limit]

    def get_dlq(self, job_id: str) -> dict[str, Any] | None:
        """Fetch details of a single dead-lettered job."""
        r = self._get_redis()
        if r:
            try:
                raw = r.hget(self.dlq_index_key, job_id)
                if raw:
                    return json.loads(raw)
                return None
            except Exception as exc:
                self._memory_fallback("read a dead-lettered job", exc)
                logger.warning("Redis get_dlq failed; using in-memory: %s", exc)

        self._memory_fallback("read a dead-lettered job")
        raw = self._mem_dlq.get(job_id)
        return json.loads(raw) if raw else None

    def replay_dlq(self, job_id: str) -> bool:
        """Replay a specific job from DLQ back into the main processing queue."""
        r = self._get_redis()
        if r:
            try:
                raw = r.hget(self.dlq_index_key, job_id)
                if not raw:
                    return False
                job = WebhookJob.from_json(raw)
                job.attempts = 0
                job.last_error = None

                pipe = r.pipeline()
                pipe.lrem(self.dlq_key, 0, job_id)
                pipe.hdel(self.dlq_index_key, job_id)
                pipe.lpush(self.queue_key, job.to_json())
                pipe.llen(self.dlq_key)
                res = pipe.execute()
                metrics_collector.set_dlq_depth(res[-1])
                logger.info("Replayed DLQ job %s back to main queue", job_id)
                return True
            except Exception as exc:
                self._memory_fallback("replay a dead-lettered job", exc)
                logger.warning("Redis replay_dlq failed; using in-memory: %s", exc)

        self._memory_fallback("replay a dead-lettered job")
        if job_id not in self._mem_dlq:
            return False

        raw = self._mem_dlq.pop(job_id)
        job = WebhookJob.from_json(raw)
        job.attempts = 0
        job.last_error = None
        self._mem_queue.insert(0, job.to_json())
        metrics_collector.set_dlq_depth(len(self._mem_dlq))
        logger.info("Replayed in-memory DLQ job %s back to main queue", job_id)
        return True

    def replay_all_dlq(self) -> int:
        """Replay all jobs currently in the DLQ."""
        r = self._get_redis()
        replayed = 0
        if r:
            try:
                job_ids = r.lrange(self.dlq_key, 0, -1)
                for jid in job_ids:
                    if self.replay_dlq(jid):
                        replayed += 1
                return replayed
            except Exception as exc:
                self._memory_fallback("replay dead-lettered jobs", exc)
                logger.warning("Redis replay_all_dlq failed; using in-memory: %s", exc)

        self._memory_fallback("replay dead-lettered jobs")
        all_ids = list(self._mem_dlq.keys())
        for jid in all_ids:
            if self.replay_dlq(jid):
                replayed += 1
        return replayed

    def purge_dlq(self) -> int:
        """Purge all jobs from the DLQ."""
        r = self._get_redis()
        if r:
            try:
                count = r.llen(self.dlq_key)
                r.delete(self.dlq_key)
                r.delete(self.dlq_index_key)
                metrics_collector.set_dlq_depth(0)
                return count
            except Exception as exc:
                self._memory_fallback("purge dead-lettered jobs", exc)
                logger.warning("Redis purge_dlq failed; using in-memory: %s", exc)

        self._memory_fallback("purge dead-lettered jobs")
        count = len(self._mem_dlq)
        self._mem_dlq.clear()
        metrics_collector.set_dlq_depth(0)
        return count

    def get_stats(self) -> dict[str, int]:
        """Return current counts of queued, delayed, and DLQ jobs."""
        r = self._get_redis()
        if r:
            try:
                pipe = r.pipeline()
                pipe.llen(self.queue_key)
                pipe.zcard(self.delayed_key)
                pipe.llen(self.dlq_key)
                q, d, dlq = pipe.execute()
                return {"queued": q, "delayed": d, "dlq": dlq}
            except Exception as exc:
                self._memory_fallback("read queue statistics", exc)
                logger.warning("Redis get_stats failed; using in-memory: %s", exc)

        self._memory_fallback("read queue statistics")
        return {
            "queued": len(self._mem_queue),
            "delayed": len(self._mem_delayed),
            "dlq": len(self._mem_dlq),
        }


# Global singleton queue instance
webhook_queue = RedisWebhookQueue()
