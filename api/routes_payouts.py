"""Marketplace payout checks: report upload, findings, claim status and digest."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agents.payouts.digest import LINK_COMMAND, LINK_MINUTES, build_digest, create_link_code
from agents.payouts.parser import ReportError, parse_report
from agents.payouts.service import get_settings, india_today, refresh_findings, save_report, summarise
from core.channels import TelegramProviderError, get_channel
from core.security import require_owner_access, require_permission
from core.tenants import tenant_setting
from core.time import utcnow
from db.base import get_db
from db.payout_models import (
    PayoutEntryORM,
    PayoutFindingORM,
    PayoutOrderORM,
    PayoutUploadORM,
)

router = APIRouter(prefix="/payouts", tags=["payouts"])
MAX_FILE_BYTES = 7 * 1024 * 1024

can_read = require_permission("orders:read")
can_write = require_permission("orders:write")


class FindingUpdate(BaseModel):
    status: Literal["open", "claimed", "rejected", "dismissed"]


class PayoutRules(BaseModel):
    claim_window_days: int = Field(ge=1, le=60)
    payout_wait_days: int = Field(ge=7, le=120)


def _upload_view(row: PayoutUploadORM) -> dict:
    return {"id": row.id, "report_type": row.report_type, "filename": row.filename, "rows_read": row.rows_read,
            "rows_new": row.rows_new, "rows_skipped": row.rows_skipped, "warnings": row.warnings,
            "created_at": row.created_at.isoformat()}


def _ingest(db: Session, filename: str, content: bytes) -> dict:
    report = parse_report(filename, content)
    upload = save_report(db, filename, report)
    refresh_findings(db)
    db.commit()
    return _upload_view(upload)


@router.post("/uploads", status_code=201)
async def upload_report(file: UploadFile = File(...), _seller: dict = Depends(can_write),
                        db: Session = Depends(get_db)) -> dict:
    content = await file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Reports must be smaller than 7 MB. Export a shorter date range.")
    try:
        return await run_in_threadpool(_ingest, db, file.filename or "", content)
    except ReportError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Another upload was being saved. Try this file again.") from exc


@router.get("/summary")
def payout_summary(_seller: dict = Depends(can_read), db: Session = Depends(get_db)) -> dict:
    # Deadlines move every day, so a page load re-runs the checks.
    result = refresh_findings(db)
    config = get_settings(db)
    db.commit()
    uploads = db.query(PayoutUploadORM).order_by(PayoutUploadORM.id.desc()).limit(10).all()
    return {
        **summarise(db), "uncheckable_orders": result.uncheckable, "missing_months": result.missing_months,
        "uploads": [_upload_view(row) for row in uploads],
        "rules": {"claim_window_days": config.claim_window_days, "payout_wait_days": config.payout_wait_days},
        "digest": {"linked": bool(config.digest_chat_id), "bot_connected": bool(tenant_setting("TELEGRAM_BOT_TOKEN"))},
    }


@router.get("/findings")
def list_findings(view: Literal["active", "closed"] = "active", limit: int = Query(50, ge=1, le=200),
                  offset: int = Query(0, ge=0), _seller: dict = Depends(can_read),
                  db: Session = Depends(get_db)) -> list[dict]:
    active = PayoutFindingORM.status.in_(("open", "claimed"))
    rows = (db.query(PayoutFindingORM).filter(active if view == "active" else ~active)
            .order_by(PayoutFindingORM.deadline.is_(None), PayoutFindingORM.deadline,
                      PayoutFindingORM.strength.desc(), PayoutFindingORM.amount_paise.desc(), PayoutFindingORM.id)
            .offset(offset).limit(limit).all())
    numbers = [row.sub_order_no for row in rows]
    orders = {o.sub_order_no: o for o in db.query(PayoutOrderORM).filter(PayoutOrderORM.sub_order_no.in_(numbers))}
    files = {u.id: u.filename for u in db.query(PayoutUploadORM)}
    today = india_today()
    out = []
    for row in rows:
        order = orders.get(row.sub_order_no)
        evidence = dict(row.evidence)
        if "rows" in evidence:
            evidence["rows"] = [{**item, "file": files.get(item.get("upload_id"))} for item in evidence["rows"]]
        out.append({
            "id": row.id, "kind": row.kind, "strength": row.strength, "sub_order_no": row.sub_order_no,
            "sku": order.sku if order else None, "product_name": order.product_name if order else None,
            "amount_paise": row.amount_paise, "credited_paise": row.credited_paise, "status": row.status,
            "deadline": row.deadline.isoformat() if row.deadline else None,
            "days_left": (row.deadline - today).days if row.deadline else None, "evidence": evidence})
    return out


@router.patch("/findings/{finding_id}")
def update_finding(finding_id: int, payload: FindingUpdate, _seller: dict = Depends(can_write),
                   db: Session = Depends(get_db)) -> dict:
    row = db.query(PayoutFindingORM).filter_by(id=finding_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="This item was not found.")
    row.status, row.updated_at = payload.status, utcnow()
    db.commit()
    return {"id": row.id, "status": row.status}


@router.put("/rules")
def update_rules(payload: PayoutRules, _seller: dict = Depends(can_write), db: Session = Depends(get_db)) -> dict:
    config = get_settings(db)
    config.claim_window_days, config.payout_wait_days = payload.claim_window_days, payload.payout_wait_days
    refresh_findings(db)
    db.commit()
    return payload.model_dump()


@router.delete("/data")
def delete_payout_data(_owner: dict = Depends(require_owner_access), db: Session = Depends(get_db)) -> dict:
    """Remove uploaded payout data and findings. Rules and the digest link are kept."""
    deleted = {model.__tablename__: db.query(model).delete(synchronize_session=False)
               for model in (PayoutFindingORM, PayoutEntryORM, PayoutOrderORM, PayoutUploadORM)}
    db.commit()
    return {"deleted": deleted}


@router.get("/digest")
def preview_digest(_seller: dict = Depends(can_read), db: Session = Depends(get_db)) -> dict:
    text = build_digest(db)
    db.commit()
    return {"text": text}


@router.post("/digest/link")
def start_digest_link(_owner: dict = Depends(require_owner_access), db: Session = Depends(get_db)) -> dict:
    if not tenant_setting("TELEGRAM_BOT_TOKEN"):
        raise HTTPException(status_code=409, detail="Connect your Telegram bot first.")
    code = create_link_code(db)
    db.commit()
    return {"message": f"{LINK_COMMAND} {code}", "bot_username": tenant_setting("TELEGRAM_BOT_USERNAME") or None,
            "expires_in_minutes": LINK_MINUTES}


@router.delete("/digest/link")
def remove_digest_link(_owner: dict = Depends(require_owner_access), db: Session = Depends(get_db)) -> dict:
    config = get_settings(db)
    config.digest_chat_id = config.link_code_hash = config.link_code_expires_at = None
    db.commit()
    return {"linked": False}


@router.post("/digest/send")
def send_digest_now(_owner: dict = Depends(require_owner_access), db: Session = Depends(get_db)) -> dict:
    config = get_settings(db)
    if not config.digest_chat_id:
        raise HTTPException(status_code=409, detail="Link your Telegram chat first.")
    text = build_digest(db)
    db.commit()
    if not text:
        return {"sent": False}
    try:
        get_channel("telegram").send_text(config.digest_chat_id, text)
    except TelegramProviderError as exc:
        raise HTTPException(status_code=502, detail="Telegram did not accept the message. Try again.") from exc
    return {"sent": True}
