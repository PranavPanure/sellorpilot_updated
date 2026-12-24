"""The seller's daily Telegram summary, in Hinglish, built from fixed templates.

Numbers are inserted from stored findings. No model writes or rephrases them.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import date, datetime, timedelta

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from agents.payouts.service import IST, get_settings, india_today, refresh_findings, summarise
from core.channels import TelegramProviderError, get_channel
from core.time import utcnow
from db.payout_models import PayoutFindingORM, PayoutOrderORM, PayoutSettingsORM

logger = logging.getLogger(__name__)

DIGEST_HOUR_IST = 9
LINK_COMMAND = "/linkseller"
LINK_MINUTES = 10

KIND_TEXT = {
    "missing_payout": "payment nahi mila (andaazan, charges se pehle)",
    "duplicate_return_charge": "return charge do baar kata",
    "short_settlement": "hisaab se kam payment aaya",
    "rto_charged": "RTO par charge laga",
    "unusual_shipping": "shipping charge normal se zyada",
    "return_not_received": "return ka paisa kata, maal wapas nahi aaya",
}


def rupees(paise: int) -> str:
    """Format paise with Indian digit grouping, showing paise only when present."""
    whole, rest = divmod(abs(paise), 100)
    text = str(whole)
    head, tail = text[:-3], text[-3:]
    while head:
        tail, head = f"{head[-2:]},{tail}", head[:-2]
    return f"{'-' if paise < 0 else ''}₹{tail}" + (f".{rest:02d}" if rest else "")


def build_digest(db: Session, today: date | None = None) -> str | None:
    """Return today's message, or None when there is nothing to act on."""
    today = today or india_today()
    refresh_findings(db, today)
    totals = summarise(db, today)
    if not (totals["likely_owed_count"] or totals["to_check_count"] or totals["claim_windows"]):
        return None
    lines = ["📒 Aaj ka payout update", ""]
    windows = (db.query(PayoutFindingORM).filter_by(kind="claim_window", status="open")
               .order_by(PayoutFindingORM.deadline).limit(3).all())
    if windows:
        lines.append(f"⏰ {totals['claim_windows']} return check karein, claim ka time chal raha hai:")
        for row in windows:
            days = (row.deadline - today).days if row.deadline else 0
            left = "aaj aakhri din" if days <= 0 else "kal tak" if days == 1 else f"{days} din baaki"
            lines.append(f"• {_label(db, row)}: {left}")
        lines.append("")
    if totals["likely_owed_count"]:
        lines.append(f"💰 {rupees(totals['likely_owed_paise'])} milna baaki lag raha hai "
                     f"({totals['likely_owed_count']} order):")
        top = (db.query(PayoutFindingORM).filter(PayoutFindingORM.strength == "strong",
                                                 PayoutFindingORM.status.in_(("open", "claimed")))
               .order_by(PayoutFindingORM.amount_paise.desc()).limit(3).all())
        lines += [f"• {_label(db, row)}: {rupees(row.amount_paise)}, {KIND_TEXT.get(row.kind, 'check karein')}"
                  for row in top]
        lines.append("")
    if totals["to_check_count"]:
        lines.append(f"🔎 {totals['to_check_count']} charge aur dekh lein ({rupees(totals['to_check_paise'])}). "
                     "Inka sahi reason bhi ho sakta hai.")
    lines.append("Claim karne se pehle SellerPilot ke Payouts page par proof dekh lein.")
    return "\n".join(lines)


def _label(db: Session, row: PayoutFindingORM) -> str:
    order = db.query(PayoutOrderORM).filter_by(sub_order_no=row.sub_order_no).first()
    name = (order.sku or order.product_name) if order else None
    return f"{name[:40]} ({row.sub_order_no})" if name else row.sub_order_no


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def create_link_code(db: Session) -> str:
    """Issue a one-time code that proves a Telegram chat belongs to the seller."""
    code = secrets.token_urlsafe(9)
    config = get_settings(db)
    config.link_code_hash = _hash(code)
    config.link_code_expires_at = utcnow() + timedelta(minutes=LINK_MINUTES)
    return code


def link_chat(db: Session, chat_id: str, code: str) -> bool:
    """Attach a chat if the code is current. Customers share this bot, so nothing else will do."""
    config = db.query(PayoutSettingsORM).first()
    if (not config or not code or not config.link_code_hash or not config.link_code_expires_at
            or config.link_code_expires_at < utcnow()
            or not secrets.compare_digest(config.link_code_hash, _hash(code))):
        return False
    config.digest_chat_id = chat_id
    config.link_code_hash = None
    config.link_code_expires_at = None
    return True


def send_due_digest(db: Session, now: datetime | None = None) -> bool:
    """Send today's digest once, after 9 am India time. Called from the minute sweep."""
    local = (now or datetime.now(IST)).astimezone(IST)
    config = db.query(PayoutSettingsORM).first()
    if (not config or not config.digest_chat_id or local.hour < DIGEST_HOUR_IST
            or config.last_digest_on == local.date()):
        return False
    # Claim the day before sending: with two workers, or a timeout after delivery, a
    # missed digest is better than the seller getting the same one every minute.
    claimed = db.execute(
        update(PayoutSettingsORM)
        .where(PayoutSettingsORM.id == config.id,
               or_(PayoutSettingsORM.last_digest_on.is_(None), PayoutSettingsORM.last_digest_on != local.date()))
        .values(last_digest_on=local.date()).execution_options(synchronize_session=False))
    db.commit()
    db.refresh(config)
    if not claimed.rowcount:  # type: ignore[attr-defined]
        return False
    text = build_digest(db, local.date())
    db.commit()
    if not text:
        return False
    try:
        get_channel("telegram").send_text(config.digest_chat_id, text)
    except TelegramProviderError as exc:
        logger.warning("Payout digest was not delivered: %s", exc)
        return False
    return True
