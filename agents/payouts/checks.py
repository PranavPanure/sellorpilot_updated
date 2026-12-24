"""Deterministic payout checks.

Two strengths are kept apart on purpose. "strong" findings are contradictions inside
the seller's own reports. "check" findings are unusual but can have a good reason, so
they are never added to the amount shown as likely owed. Bad claims cost a seller
credibility with the marketplace, so when data is missing a check stays silent.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median
from typing import Any, Iterable

SETTLEMENT_TOLERANCE_PAISE = 100
OUTLIER_MIN_ORDERS = 6
OUTLIER_RATIO = 1.25
OUTLIER_MIN_PAISE = 1000
RETURN_OVERDUE_DAYS = 30
FIRST_PAYOUT_DAYS = 5
RETURN_DONE_WORDS = ("DELIVERED", "RECEIVED", "COMPLETE", "CLOSED")
CREDIT_LINES = ("compensation", "claims")


@dataclass(frozen=True)
class Rules:
    claim_window_days: int = 7
    payout_wait_days: int = 30


@dataclass
class Finding:
    kind: str
    strength: str
    sub_order_no: str
    amount_paise: int
    evidence: dict[str, Any]
    deadline: date | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.sub_order_no}"


@dataclass
class CheckResult:
    findings: list[Finding] = field(default_factory=list)
    credits: dict[str, int] = field(default_factory=dict)
    # Delivered orders that no uploaded payment file covers yet.
    uncheckable: int = 0
    missing_months: list[str] = field(default_factory=list)


def _months(start: date, end: date) -> set[tuple[int, int]]:
    out, cursor = set(), start.replace(day=1)
    while cursor <= end:
        out.add((cursor.year, cursor.month))
        cursor = (cursor + timedelta(days=32)).replace(day=1)
    return out


def _is_rto(order: Any) -> bool:
    return order.return_type == "rto" or "RTO" in (order.status or "")


def _return_done(order: Any) -> bool:
    status = order.return_status or ""
    if "UNDELIVERED" in status or status.startswith("NOT_"):
        return order.return_received_on is not None
    return order.return_received_on is not None or any(word in status for word in RETURN_DONE_WORDS)


def _source(entry: Any) -> dict[str, Any]:
    return {"upload_id": entry.upload_id, "row": entry.source_row,
            "transaction_id": entry.transaction_id, "paid_on": entry.payment_date.isoformat()}


def run_checks(orders: Iterable[Any], entries: Iterable[Any], trusted_uploads: set[int],
               rules: Rules, today: date) -> CheckResult:
    by_order: dict[str, list[Any]] = defaultdict(list)
    for entry in entries:
        by_order[entry.sub_order_no].append(entry)
    order_map = {order.sub_order_no: order for order in orders}
    result = CheckResult()
    paid_dates = [entry.payment_date for rows in by_order.values() for entry in rows]
    latest_payment = max(paid_dates, default=None)
    paid_months = {(d.year, d.month) for d in paid_dates}
    gaps: set[tuple[int, int]] = set()
    usual = _usual_charges(order_map, by_order)

    for sub_order, order in order_map.items():
        rows = by_order.get(sub_order, [])
        found: list[Finding] = []

        if not rows:
            missing = _missing_payout(order, rules, today, latest_payment, paid_months, gaps)
            if missing == "unknown":
                result.uncheckable += 1
            elif isinstance(missing, Finding):
                found.append(missing)
        else:
            found += _return_charges(order, rows)
            found += _short_settlement(order, rows, trusted_uploads)
            found += _unusual_charges(order, rows, usual)
            found += _return_not_received(order, rows, today)

        credit = sum(max(0, row.lines.get(name, 0)) for row in rows for name in CREDIT_LINES)
        if credit:
            result.credits[sub_order] = credit
        result.findings += _after_credit(found, credit)

        received = order.return_received_on
        if received and received <= today <= received + timedelta(days=rules.claim_window_days) and not credit:
            result.findings.append(Finding(
                "claim_window", "deadline", sub_order, order.price_paise or 0,
                {"received_on": received.isoformat(), "return_type": order.return_type},
                deadline=received + timedelta(days=rules.claim_window_days)))
    result.missing_months = [f"{year}-{month:02d}" for year, month in sorted(gaps)]
    return result


def _missing_payout(order: Any, rules: Rules, today: date, latest: date | None,
                    paid_months: set[tuple[int, int]], gaps: set[tuple[int, int]]) -> Finding | str | None:
    if order.status != "DELIVERED" or not order.order_date or order.return_type:
        return None
    due = order.order_date + timedelta(days=rules.payout_wait_days)
    if due > today:
        return None
    needed = _months(order.order_date + timedelta(days=FIRST_PAYOUT_DAYS), due) - paid_months
    if needed or latest is None or latest < due:
        gaps |= needed or {(due.year, due.month)}
        return "unknown"
    return Finding("missing_payout", "strong", order.sub_order_no, order.price_paise or 0, {
        "order_date": order.order_date.isoformat(), "expected_by": due.isoformat(),
        "payments_seen_until": latest.isoformat(), "estimate": True})


def _return_charges(order: Any, rows: list[Any]) -> list[Finding]:
    charged = [row for row in rows if row.lines.get("return_shipping", 0) < 0]
    reversed_paise = sum(max(0, row.lines.get("return_shipping", 0)) for row in rows)
    if not charged:
        return []
    amounts = [-row.lines["return_shipping"] for row in charged]
    outstanding = sum(amounts) - reversed_paise
    out, excess = [], 0
    if len(charged) > order.quantity:
        excess = min(outstanding, sum(amounts) - order.quantity * max(amounts) - reversed_paise)
        if excess > 0:
            repeated = len(set(amounts)) < len(amounts)
            out.append(Finding("duplicate_return_charge", "strong" if repeated else "check",
                               order.sub_order_no, excess,
                               {"charges_paise": amounts, "quantity": order.quantity,
                                "rows": [_source(row) for row in charged]}))
    rest = outstanding - max(0, excess)
    if _is_rto(order) and rest > 0:
        out.append(Finding("rto_charged", "check", order.sub_order_no, rest,
                           {"charges_paise": amounts, "rows": [_source(row) for row in charged]}))
    return out


def _short_settlement(order: Any, rows: list[Any], trusted: set[int]) -> list[Finding]:
    short = []
    for row in rows:
        gap = sum(row.lines.values()) - row.settled_paise
        if row.upload_id in trusted and gap > SETTLEMENT_TOLERANCE_PAISE:
            short.append((gap, row))
    if not short:
        return []
    return [Finding("short_settlement", "strong", order.sub_order_no, sum(gap for gap, _ in short), {
        "rows": [{**_source(row), "expected_paise": sum(row.lines.values()),
                  "settled_paise": row.settled_paise} for _, row in short]})]


def _usual_charges(orders: dict[str, Any], by_order: dict[str, list[Any]]) -> dict[tuple[str, str], int]:
    samples: dict[tuple[str, str], list[int]] = defaultdict(list)
    for sub_order, rows in by_order.items():
        order = orders.get(sub_order)
        if not order or not order.sku:
            continue
        for line in ("shipping", "return_shipping"):
            charges = [-row.lines[line] for row in rows if row.lines.get(line, 0) < 0]
            if charges:
                samples[(order.sku, line)].append(max(charges) // order.quantity)
    return {key: int(median(values)) for key, values in samples.items() if len(values) >= OUTLIER_MIN_ORDERS}


def _unusual_charges(order: Any, rows: list[Any], usual: dict[tuple[str, str], int]) -> list[Finding]:
    total, details = 0, []
    for line in ("shipping", "return_shipping"):
        normal = usual.get((order.sku, line))
        charged = [row for row in rows if row.lines.get(line, 0) < 0]
        if not normal or not charged:
            continue
        # An RTO should carry no return charge at all; rto_charged already covers it.
        if line == "return_shipping" and _is_rto(order):
            continue
        row = min(charged, key=lambda item: item.lines[line])
        expected = normal * order.quantity
        extra = -row.lines[line] - expected
        if extra >= OUTLIER_MIN_PAISE and -row.lines[line] > expected * OUTLIER_RATIO:
            total += extra
            details.append({**_source(row), "line": line, "charged_paise": -row.lines[line], "usual_paise": expected})
    return [Finding("unusual_shipping", "check", order.sub_order_no, total, {"rows": details})] if details else []


def _return_not_received(order: Any, rows: list[Any], today: date) -> list[Finding]:
    reversed_sale = -sum(row.lines.get("sale_return", 0) for row in rows)
    if (reversed_sale <= 0 or not order.return_created_on or not order.return_status or _return_done(order)
            or order.return_created_on + timedelta(days=RETURN_OVERDUE_DAYS) > today):
        return []
    return [Finding("return_not_received", "check", order.sub_order_no, reversed_sale, {
        "return_created_on": order.return_created_on.isoformat(), "return_status": order.return_status})]


def _after_credit(found: list[Finding], credit: int) -> list[Finding]:
    """Take money the marketplace already gave back off what is still flagged."""
    out = []
    for finding in sorted(found, key=lambda item: item.strength != "strong"):
        used = min(credit, finding.amount_paise)
        if used:
            credit -= used
            finding.amount_paise -= used
            finding.evidence["already_credited_paise"] = used
            if finding.amount_paise == 0:
                continue
        out.append(finding)
    return out
