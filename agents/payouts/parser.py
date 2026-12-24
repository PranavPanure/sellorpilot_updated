"""Read Meesho supplier reports into plain rows.

Columns are matched by header name, never by position, and only the columns named
here are read. Buyer names, phones, addresses and states are therefore dropped
without the parser needing to recognise them. A file whose headers match no known
report is refused rather than guessed at.

The header names follow Meesho's exports as publicly described; they have not been
verified against a live seller's file. Aliases are the place to fix a mismatch.
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

MAX_ROWS = 50_000
MAX_UNPACKED_BYTES = 120 * 1024 * 1024
HEADER_SEARCH_ROWS = 10
# A few odd rows are discrepancies; a large share means the columns are misread.
MAX_UNBALANCED_SHARE = 0.2
SUM_TOLERANCE_PAISE = 100

ORDER_INFO = {
    "sku": ("suppliersku", "sku"),
    "product_name": ("productname",),
    "quantity": ("quantity", "qty"),
    "order_date": ("orderdate",),
}
SUB_ORDER = ("suborderno", "subordernumber", "suborderid", "suborder")

# Signed amounts that together make up the settlement.
CHARGE_COLUMNS = {
    "sale": ("totalsaleamount",),
    "sale_return": ("totalsalereturnamount",),
    "fixed_fee": ("fixedfee",),
    "warehousing_fee": ("warehousingfee",),
    "return_premium": ("returnpremium",),
    "return_premium_reversal": ("returnpremiumofreturn",),
    "commission": ("meeshocommission",),
    "gold_fee": ("meeshogoldplatformfee",),
    "mall_fee": ("meeshomallplatformfee",),
    "return_shipping": ("returnshippingcharge",),
    "gst_compensation": ("gstcompensation",),
    "shipping": ("shippingcharge",),
    "other_charges": ("netothersupportservicecharges",),
    "other_charges_gst": ("gstonnetothersupportservicecharges",),
    "tcs": ("tcs",),
    "tds": ("tds",),
    "compensation": ("compensation",),
    "claims": ("claims",),
    "recovery": ("recovery",),
}

# Recognised and deliberately unused, so they do not raise an unknown-column warning.
KNOWN_UNUSED = {
    "dispatchdate", "catalogid", "ordersource", "productgst", "pricetype", "transactionid",
    "liveorderstatus", "listingprice", "meeshocommissionpercentage", "othersupportservicecharges",
    "waivers", "tdsrate", "compensationreason", "claimsreason", "recoveryreason",
}


class ReportError(ValueError):
    """The file cannot be used. The message is shown to the seller."""


@dataclass
class OrderRow:
    sub_order_no: str
    values: dict[str, Any]


@dataclass
class EntryRow:
    sub_order_no: str
    transaction_id: str | None
    payment_date: date
    settled_paise: int
    lines: dict[str, int]
    source_row: int


@dataclass
class ParsedReport:
    report_type: str
    rows_read: int = 0
    rows_skipped: int = 0
    orders: list[OrderRow] = field(default_factory=list)
    entries: list[EntryRow] = field(default_factory=list)
    sums_verified: bool = False
    warnings: list[str] = field(default_factory=list)


def _norm(header: Any) -> str:
    text = re.sub(r"\([^)]*\)", "", str(header or "").lower())
    return re.sub(r"[^a-z0-9]", "", text)


def to_paise(value: Any) -> int:
    """Convert a report amount to whole paise; blank means zero."""
    if value is None:
        return 0
    text = str(value).strip()
    if text.lower() in {"", "-", "na", "n/a", "nan", "none", "null"}:
        return 0
    negative = text.startswith("(") and text.endswith(")")
    text = re.sub(r"(?i)rs\.?|inr|[₹,\s()]", "", text)
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"'{value}' is not an amount") from exc
    if not amount.is_finite() or abs(amount) > Decimal("100000000"):
        raise ValueError(f"'{value}' is not a usable amount")
    paise = int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return -abs(paise) if negative else paise


def to_date(value: Any) -> date | None:
    """Parse a report date. Ambiguous numeric dates are read day first, as in India."""
    if value is None or str(value).strip().lower() in {"", "-", "na", "n/a", "none"}:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = re.split(r"[T ](?=\d{1,2}:)", str(value).strip())[0].strip()
    for pattern in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%b %d, %Y", "%d-%m-%y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    raise ValueError(f"'{value}' is not a date")


def _text(value: Any, limit: int) -> str | None:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value if value is not None else "").strip()
    return text[:limit] or None


def _sheets(filename: str, content: bytes) -> list[list[list[Any]]]:
    name = filename.lower()
    if name.endswith(".csv"):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("cp1252", errors="replace")
        try:
            return [list(csv.reader(io.StringIO(text)))]
        except csv.Error as exc:
            raise ReportError("This CSV file could not be read. Download it again and retry.") from exc
    if name.endswith(".xlsx"):
        return _workbook(content)
    if name.endswith(".zip"):
        raise ReportError("Unzip the download first, then upload the Excel or CSV file inside it.")
    raise ReportError("Upload an .xlsx or .csv report downloaded from the Meesho Supplier Panel.")


def _workbook(content: bytes) -> list[list[list[Any]]]:
    from openpyxl import load_workbook

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_BYTES:
                raise ReportError("This workbook is too large. Export a shorter date range.")
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        sheets = []
        for sheet in book.worksheets:
            sheet.reset_dimensions()  # exported files often declare the wrong size
            rows: list[list[Any]] = []
            for row in sheet.iter_rows(values_only=True):
                rows.append(list(row))
                if len(rows) > MAX_ROWS + HEADER_SEARCH_ROWS:
                    break
            sheets.append(rows)
        book.close()
        return sheets
    except ReportError:
        raise
    except Exception as exc:  # openpyxl raises many types for a damaged workbook
        raise ReportError("This Excel file could not be read. Download it again and retry.") from exc


def _find(columns: dict[str, int], names: tuple[str, ...]) -> int | None:
    return next((columns[name] for name in names if name in columns), None)


def _classify(columns: dict[str, int]) -> str | None:
    if _find(columns, SUB_ORDER) is None:
        return None
    if "finalsettlementamount" in columns and "paymentdate" in columns:
        return "payments"
    if "returncreateddate" in columns or "typeofreturn" in columns:
        return "returns"
    if "reasonforcreditentry" in columns or "orderstatus" in columns:
        return "orders"
    return None


def parse_report(filename: str, content: bytes) -> ParsedReport:
    """Identify a Meesho report by its headers and read the rows that matter."""
    for rows in _sheets(filename, content):
        for index, header in enumerate(rows[:HEADER_SEARCH_ROWS]):
            columns: dict[str, int] = {}
            for position, cell in enumerate(header):
                key = _norm(cell)
                if key:
                    columns.setdefault(key, position)
            kind = _classify(columns)
            if kind:
                body = rows[index + 1:]
                if len(body) > MAX_ROWS:
                    raise ReportError(f"This file has more than {MAX_ROWS:,} rows. Export a shorter date range.")
                return _read(kind, columns, body, first_row=index + 2)
    raise ReportError(
        "This doesn't look like a Meesho orders, payments or returns report. "
        "Nothing was saved. Check that you downloaded one of those three files."
    )


def _read(kind: str, columns: dict[str, int], body: list[list[Any]], first_row: int) -> ParsedReport:
    report = ParsedReport(report_type=kind)
    sub_col = _find(columns, SUB_ORDER)
    assert sub_col is not None
    problems: list[str] = []
    unpaid = 0
    if kind == "payments":
        known = KNOWN_UNUSED | {n for names in (*ORDER_INFO.values(), *CHARGE_COLUMNS.values(), SUB_ORDER) for n in names}
        unknown = sorted(set(columns) - known - {"paymentdate", "finalsettlementamount"})
        if unknown:
            report.warnings.append(f"Ignored columns this app doesn't recognise: {', '.join(unknown[:6])}.")

    for offset, row in enumerate(body):
        def cell(names: tuple[str, ...], row: list[Any] = row) -> Any:
            position = _find(columns, names)
            return row[position] if position is not None and position < len(row) else None

        if all(value is None or str(value).strip() == "" for value in row):
            continue
        sub_order = _text(row[sub_col] if sub_col < len(row) else None, 64)
        # Exports carry description or total rows; real sub-order numbers contain digits.
        if not sub_order or not re.search(r"\d{4}", sub_order):
            continue
        report.rows_read += 1
        try:
            values: dict[str, Any] = {
                "sku": _text(cell(ORDER_INFO["sku"]), 128),
                "product_name": _text(cell(ORDER_INFO["product_name"]), 255),
                "order_date": to_date(cell(ORDER_INFO["order_date"])),
            }
            quantity = cell(ORDER_INFO["quantity"])
            if quantity not in (None, ""):
                values["quantity"] = max(1, int(Decimal(str(quantity).strip())))
            if kind == "payments":
                values["status"] = _status(cell(("liveorderstatus",)))
                paid_on = to_date(cell(("paymentdate",)))
                if paid_on is None:
                    unpaid += 1
                else:
                    lines = {name: to_paise(cell(names)) for name, names in CHARGE_COLUMNS.items()}
                    report.entries.append(EntryRow(
                        sub_order, _text(cell(("transactionid",)), 128), paid_on,
                        to_paise(cell(("finalsettlementamount",))),
                        {name: amount for name, amount in lines.items() if amount}, first_row + offset))
            elif kind == "orders":
                values["status"] = _status(cell(("reasonforcreditentry", "orderstatus")))
                price = cell(("supplierdiscountedprice",))
                values["price_paise"] = to_paise(price if price not in (None, "") else cell(("supplierlistedprice",))) or None
            else:
                kind_text = (_text(cell(("typeofreturn", "returntype")), 80) or "").lower()
                values["return_type"] = "rto" if "rto" in kind_text or "courier" in kind_text else "customer"
                values["return_status"] = _status(cell(("status", "returnstatus")))
                values["return_created_on"] = to_date(cell(("returncreateddate",)))
                values["return_received_on"] = to_date(cell(
                    ("delivereddate", "returndelivereddate", "deliveredon", "returnreceiveddate")))
            report.orders.append(OrderRow(sub_order, {k: v for k, v in values.items() if v is not None}))
        except (ValueError, InvalidOperation) as exc:
            report.rows_skipped += 1
            if len(problems) < 3:
                problems.append(f"row {first_row + offset}: {exc}")

    if not report.rows_read:
        raise ReportError("This report has the right columns but no order rows.")
    if report.rows_skipped == report.rows_read:
        raise ReportError(f"None of the rows could be read ({'; '.join(problems)}). Nothing was saved.")
    if problems:
        report.warnings.append(f"Skipped {report.rows_skipped} unreadable row(s): {'; '.join(problems)}.")
    if unpaid:
        report.warnings.append(f"{unpaid} row(s) have no payment date yet, so they are not counted as paid.")
    if kind == "payments":
        _verify_sums(report)
    if kind == "returns" and not any("return_received_on" in order.values for order in report.orders):
        report.warnings.append("No return delivery dates were found, so claim deadlines can't be calculated.")
    return report


def _status(value: Any) -> str | None:
    text = _text(value, 48)
    return re.sub(r"[\s-]+", "_", text).upper() if text else None


def _verify_sums(report: ParsedReport) -> None:
    """Trust per-row sums only when the file as a whole adds up."""
    if not report.entries:
        return
    tally = Counter(abs(sum(e.lines.values()) - e.settled_paise) <= SUM_TOLERANCE_PAISE for e in report.entries)
    report.sums_verified = tally[False] / len(report.entries) <= MAX_UNBALANCED_SHARE
    if not report.sums_verified:
        report.warnings.append(
            f"In {tally[False]} of {len(report.entries)} rows the charges don't add up to the settlement, so this "
            "file's columns may differ from what the app expects. Short-payment checks are off for this file.")
