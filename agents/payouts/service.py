"""Store parsed reports, refresh findings and summarise them for one seller.

Callers run inside a tenant scope; db/tenant_scope.py filters and stamps every row.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator

from sqlalchemy.orm import Session

from agents.payouts.checks import CheckResult, Rules, run_checks
from agents.payouts.parser import EntryRow, ParsedReport
from core.time import utcnow
from db.payout_models import (
    PayoutEntryORM,
    PayoutFindingORM,
    PayoutOrderORM,
    PayoutSettingsORM,
    PayoutUploadORM,
)

MARKETPLACE = "meesho"
IST = timezone(timedelta(hours=5, minutes=30))
SELLER_STATUSES = ("open", "claimed", "rejected", "dismissed")
ACTIVE_STATUSES = ("open", "claimed")


def india_today() -> date:
    return datetime.now(IST).date()


def get_settings(db: Session) -> PayoutSettingsORM:
    row = db.query(PayoutSettingsORM).first()
    if row is None:
        row = PayoutSettingsORM(claim_window_days=7, payout_wait_days=30)
        db.add(row)
        db.flush()
    return row


def _chunks(values: list[str], size: int = 500) -> Iterator[list[str]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _entry_keys(entries: list[EntryRow]) -> list[str]:
    """Identify each payment row by content, so re-uploading a file adds nothing.

    Two identical rows inside one file are two real charges - that is what a duplicate
    deduction looks like - so repeats are numbered rather than merged.
    """
    seen: Counter[str] = Counter()
    keys = []
    for entry in entries:
        base = json.dumps([MARKETPLACE, entry.sub_order_no, entry.transaction_id, entry.payment_date.isoformat(),
                           entry.settled_paise, sorted(entry.lines.items())])
        seen[base] += 1
        keys.append(hashlib.sha256(f"{base}#{seen[base]}".encode()).hexdigest())
    return keys


def _status_rank(status: str | None) -> int:
    text = status or ""
    if any(word in text for word in ("RTO", "RETURN", "CANCEL", "LOST")):
        return 3
    return 2 if text == "DELIVERED" else 1 if text else 0


def save_report(db: Session, filename: str, report: ParsedReport) -> PayoutUploadORM:
    upload = PayoutUploadORM(
        marketplace=MARKETPLACE, report_type=report.report_type, filename=filename[:255],
        rows_read=report.rows_read, rows_new=0, rows_skipped=report.rows_skipped,
        sums_verified=report.sums_verified, warnings=report.warnings)
    db.add(upload)
    db.flush()

    numbers = list({row.sub_order_no for row in report.orders})
    known: dict[str, PayoutOrderORM] = {}
    for chunk in _chunks(numbers):
        for row in db.query(PayoutOrderORM).filter(PayoutOrderORM.sub_order_no.in_(chunk)):
            known[row.sub_order_no] = row
    new_orders = 0
    for parsed in report.orders:
        order = known.get(parsed.sub_order_no)
        if order is None:
            order = PayoutOrderORM(marketplace=MARKETPLACE, sub_order_no=parsed.sub_order_no, quantity=1)
            db.add(order)
            known[parsed.sub_order_no] = order
            new_orders += 1
        for name, value in parsed.values.items():
            # An older export must not turn a returned order back into a delivered one.
            if name == "status" and _status_rank(value) < _status_rank(order.status):
                continue
            setattr(order, name, value)

    new_entries = 0
    keys = _entry_keys(report.entries)
    present: set[str] = set()
    for chunk in _chunks(keys):
        present.update(key for (key,) in db.query(PayoutEntryORM.entry_key).filter(PayoutEntryORM.entry_key.in_(chunk)))
    for key, entry in zip(keys, report.entries, strict=True):
        if key in present:
            continue
        db.add(PayoutEntryORM(
            entry_key=key, upload_id=upload.id, source_row=entry.source_row, marketplace=MARKETPLACE,
            sub_order_no=entry.sub_order_no, transaction_id=entry.transaction_id,
            payment_date=entry.payment_date, settled_paise=entry.settled_paise, lines=entry.lines))
        new_entries += 1
    upload.rows_new = new_entries if report.report_type == "payments" else new_orders
    db.flush()
    return upload


def refresh_findings(db: Session, today: date | None = None) -> CheckResult:
    """Re-run every check and bring stored findings in line with the result."""
    today = today or india_today()
    config = get_settings(db)
    entries = db.query(PayoutEntryORM).all()
    trusted = {row.id for row in db.query(PayoutUploadORM).filter(PayoutUploadORM.sums_verified.is_(True))}
    result = run_checks(db.query(PayoutOrderORM).all(), entries, trusted,
                        Rules(config.claim_window_days, config.payout_wait_days), today)
    settled: Counter[str] = Counter()
    for entry in entries:
        settled[entry.sub_order_no] += entry.settled_paise

    stored = {row.finding_key: row for row in db.query(PayoutFindingORM).all()}
    now = utcnow()
    for finding in result.findings:
        row = stored.pop(finding.key, None)
        if row is None:
            row = PayoutFindingORM(finding_key=finding.key, kind=finding.kind, status="open",
                                   sub_order_no=finding.sub_order_no, credited_paise=0)
            db.add(row)
        elif row.status in ("resolved", "expired", "credited"):
            row.status = "open"
        elif row.status == "claimed" and finding.amount_paise < row.amount_paise:
            row.credited_paise += row.amount_paise - finding.amount_paise
        row.strength, row.amount_paise = finding.strength, finding.amount_paise
        row.evidence, row.deadline, row.updated_at = finding.evidence, finding.deadline, now

    for row in stored.values():
        if row.status not in ACTIVE_STATUSES:
            continue
        # Only money visible in an uploaded file counts as recovered.
        came_back = settled[row.sub_order_no] if row.kind == "missing_payout" else result.credits.get(row.sub_order_no, 0)
        if row.status == "claimed" and came_back > 0:
            recovered = min(came_back, row.amount_paise) if row.amount_paise else came_back
            row.credited_paise += recovered
            row.status = "credited"
        elif row.kind == "claim_window":
            # A claim already filed is still waiting for its answer after the window shuts.
            if row.status == "claimed":
                continue
            row.status = "expired"
        else:
            row.status = "resolved"
        row.updated_at = now
    config.last_checked_on = today
    db.flush()
    return result


def summarise(db: Session, today: date | None = None) -> dict[str, Any]:
    today = today or india_today()
    active = db.query(PayoutFindingORM).filter(PayoutFindingORM.status.in_(ACTIVE_STATUSES)).all()
    strong = [row for row in active if row.strength == "strong"]
    check = [row for row in active if row.strength == "check"]
    windows = [row for row in active if row.kind == "claim_window" and row.status == "open"]
    credited = [paise for (paise,) in db.query(PayoutFindingORM.credited_paise)]
    return {
        "likely_owed_paise": sum(row.amount_paise for row in strong), "likely_owed_count": len(strong),
        "to_check_paise": sum(row.amount_paise for row in check), "to_check_count": len(check),
        "claim_windows": len(windows),
        "closing_soon": sum(1 for row in windows if row.deadline and row.deadline <= today + timedelta(days=1)),
        "recovered_paise": sum(credited),
        "orders": db.query(PayoutOrderORM).count(),
        "payment_rows": db.query(PayoutEntryORM).count(),
    }
