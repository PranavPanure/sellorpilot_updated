"""Administrative API endpoints for queue monitoring and Dead Letter Queue (DLQ) replay."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from core.queue import webhook_queue
from core.security import require_owner_access, require_seller_access

router = APIRouter(prefix="/admin/queue", tags=["admin-queue"])


class ReplayPayload(BaseModel):
    job_id: str | None = Field(default=None, description="Specific dead-lettered job ID to replay")
    replay_all: bool = Field(default=False, description="Replay all dead-lettered jobs if True")


@router.get("/status")
def get_queue_status(
    _admin: dict[str, Any] = Depends(require_seller_access),
) -> dict[str, Any]:
    """Retrieve counts for pending, delayed-retry, and dead-lettered webhook jobs."""
    stats = webhook_queue.get_stats()
    return {"status": "ok", "stats": stats}


@router.get("/dlq")
def list_dlq_jobs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _admin: dict[str, Any] = Depends(require_seller_access),
) -> dict[str, Any]:
    """List dead-lettered webhook jobs with pagination."""
    items = webhook_queue.list_dlq(limit=limit, offset=offset)
    stats = webhook_queue.get_stats()
    return {
        "items": items,
        "total_dlq_count": stats.get("dlq", len(items)),
        "limit": limit,
        "offset": offset,
    }


@router.get("/dlq/{job_id}")
def get_dlq_job(
    job_id: str,
    _admin: dict[str, Any] = Depends(require_seller_access),
) -> dict[str, Any]:
    """Retrieve full details for a single dead-lettered webhook job."""
    job = webhook_queue.get_dlq(job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DLQ job not found.")
    return {"job": job}


@router.post("/dlq/replay")
def replay_dlq_jobs(
    payload: ReplayPayload,
    _admin: dict[str, Any] = Depends(require_owner_access),
) -> dict[str, Any]:
    """Replay a specific dead-lettered job or all jobs back to the processing queue."""
    if payload.replay_all:
        count = webhook_queue.replay_all_dlq()
        return {"replayed": count, "message": f"Successfully replayed {count} dead-lettered jobs."}

    if payload.job_id:
        success = webhook_queue.replay_dlq(payload.job_id)
        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DLQ job not found.")
        return {"replayed": 1, "job_id": payload.job_id, "message": "Job replayed successfully."}

    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Specify job_id or set replay_all=True.")


@router.delete("/dlq")
def purge_dlq_jobs(
    _admin: dict[str, Any] = Depends(require_owner_access),
) -> dict[str, Any]:
    """Purge all jobs from the dead-letter queue."""
    purged = webhook_queue.purge_dlq()
    return {"purged": purged, "message": f"Purged {purged} dead-lettered jobs."}
