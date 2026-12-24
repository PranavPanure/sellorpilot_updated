"""Write made-up Meesho reports with known mistakes planted in them.

    python scripts/payout_sample.py            # files to upload, in ./payout-samples
    python scripts/evaluate_payouts.py         # score the checker against the answers

The files imitate Meesho's column names. They are not real seller data, and the
planted mistakes are ones this project chose, so results on them do not show how the
checker performs on a real account.
"""
from __future__ import annotations

import argparse
import csv
import io
import random
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

PAYMENT_HEADERS = [
    "Sub Order No", "Order Date", "Dispatch Date", "Product Name", "Supplier SKU", "Live Order Status",
    "Listing Price (Incl. taxes)", "Quantity", "Transaction ID", "Payment Date", "Final Settlement Amount",
    "Total Sale Amount (Incl. Shipping & GST)", "Total Sale Return Amount (Incl. Shipping & GST)",
    "Return Shipping Charge (Incl. GST)", "Shipping Charge (Incl. GST)", "TCS", "TDS", "Compensation", "Claims",
    "Recovery",
]
ORDER_HEADERS = ["Reason for Credit Entry", "Sub Order No", "Order Date", "Customer State", "Product Name", "SKU",
                 "Size", "Quantity", "Supplier Discounted Price (Incl GST and Commission)"]
RETURN_HEADERS = ["Product Name", "SKU", "Qty", "Suborder Number", "Order Date", "Return Created Date",
                  "Type of Return", "Status", "Delivered Date"]
# name, price, shipping, return shipping (rupees)
PRODUCTS = [("Cotton Kurti", "KURTI-01", 399, 62, 145), ("Printed Bedsheet", "BED-02", 549, 88, 190),
            ("Steel Bottle", "BTL-03", 299, 55, 120), ("Kids T-Shirt", "TEE-04", 199, 48, 110),
            ("Wall Clock", "CLK-05", 449, 74, 165)]


@dataclass
class Sample:
    orders: list[list] = field(default_factory=list)
    payments: list[list] = field(default_factory=list)
    returns: list[list] = field(default_factory=list)
    # (kind, sub order) pairs a perfect checker would report
    answers: set[tuple[str, str]] = field(default_factory=set)

    def files(self) -> dict[str, bytes]:
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "Order Payments"
        sheet.append(["Order Related Details"])
        for row in (PAYMENT_HEADERS, *self.payments):
            sheet.append(row)
        buffer = io.BytesIO()
        book.save(buffer)
        return {"orders.csv": _csv(ORDER_HEADERS, self.orders), "returns.csv": _csv(RETURN_HEADERS, self.returns),
                "payments.xlsx": buffer.getvalue()}


def _csv(headers: list[str], rows: list[list]) -> bytes:
    out = io.StringIO()
    csv.writer(out).writerows([headers, *rows])
    return out.getvalue().encode("utf-8")


def make_sample(seed: int, today: date, count: int = 600) -> Sample:
    """Build about three months of orders, some with mistakes and some merely unusual."""
    rng = random.Random(seed)
    sample = Sample()
    for index in range(count):
        name, sku, price, ship, back = rng.choice(PRODUCTS)
        number = f"{100000000 + seed * 10000 + index}_1"
        ordered = today - timedelta(days=rng.randint(1, 90))
        quantity = 2 if rng.random() < 0.06 else 1
        zone = rng.choice([1.0, 1.0, 1.0, 1.1, 1.15])  # ordinary distance pricing
        shipping, gross = round(ship * zone * quantity, 2), price * quantity
        delivered = ordered + timedelta(days=rng.randint(3, 8))
        paid = delivered + timedelta(days=rng.randint(6, 9))
        rng_fate = rng.random()
        fate = "DELIVERED" if rng_fate < 0.70 else "RETURN" if rng_fate < 0.86 else "RTO_COMPLETE" if rng_fate < 0.97 else "CANCELLED"
        if delivered > today and fate != "CANCELLED":
            fate = "SHIPPED"
        sample.orders.append([fate, number, ordered.isoformat(), "Maharashtra", name, sku, "Free Size", quantity, gross])

        def pay(when: date, *, sale: float = 0, back_sale: float = 0, back_ship: float = 0, shipped: float = 0,
                compensation: float = 0, short: float = 0, tag: str = "A", number=number, ordered=ordered,
                name=name, sku=sku, price=price, quantity=quantity, fate=fate) -> None:
            tcs = -round((sale + back_sale) * 0.005, 2)
            tds = -round((sale + back_sale) * 0.001, 2)
            total = round(sale + back_sale + back_ship + shipped + tcs + tds + compensation - short, 2)
            sample.payments.append([number, ordered.isoformat(), None, name, sku, fate, price, quantity,
                                    f"TX{number}{tag}", when.isoformat(), total, sale, back_sale, back_ship,
                                    shipped, tcs, tds, compensation, 0, 0])

        roll = rng.random()
        if fate == "DELIVERED":
            if roll < 0.04:
                # Only knowable once the payout is overdue and later payments are on file.
                if ordered + timedelta(days=30) <= today - timedelta(days=5):
                    sample.answers.add(("missing_payout", number))
                    continue
            if paid > today:
                continue
            if 0.04 <= roll < 0.08:
                pay(paid, sale=gross, shipped=-shipping, short=rng.choice([25, 40, 75]))
                sample.answers.add(("short_settlement", number))
            elif 0.08 <= roll < 0.12:
                pay(paid, sale=gross, shipped=-round(shipping * rng.uniform(1.5, 2.2), 2))
                sample.answers.add(("unusual_shipping", number))
            elif 0.12 <= roll < 0.15:  # paid late, but paid: not a mistake
                pay(min(today, paid + timedelta(days=14)), sale=gross, shipped=-shipping)
            else:
                pay(paid, sale=gross, shipped=-shipping)
        elif fate == "RETURN":
            created = delivered + timedelta(days=rng.randint(1, 5))
            if created > today:
                continue
            arrived: date | None = created + timedelta(days=rng.randint(4, 12))
            lost = roll < 0.12 and created + timedelta(days=30) <= today
            if lost or (arrived and arrived > today):
                arrived = None
            sample.returns.append([name, sku, quantity, number, ordered.isoformat(), created.isoformat(),
                                   "Customer Return", "Delivered" if arrived else "In Transit",
                                   arrived.isoformat() if arrived else ""])
            when = created + timedelta(days=7)
            compensated = 0.36 <= roll < 0.42
            if arrived and today <= arrived + timedelta(days=7) and not (compensated and when <= today):
                sample.answers.add(("claim_window", number))
            if when > today:
                continue
            charge = round(back * quantity, 2)
            # Compensation for a whole lost return leaves nothing owed: a tempting false alarm.
            pay(when, sale=gross, back_sale=-gross, back_ship=-charge, compensation=gross if compensated else 0)
            if lost:
                sample.answers.add(("return_not_received", number))
            if 0.12 <= roll < 0.24:
                pay(when, back_ship=-charge, tag="B")
                sample.answers.add(("duplicate_return_charge", number))
            elif 0.24 <= roll < 0.30:  # charged twice, then put right
                pay(when, back_ship=-charge, tag="B")
                pay(when, back_ship=charge, tag="C")
        elif fate == "RTO_COMPLETE" and roll < 0.12 and paid <= today:
            pay(paid, back_ship=-back)
            sample.answers.add(("rto_charged", number))
    return sample


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default="payout-samples")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from agents.payouts.service import india_today

    target = Path(args.out)
    target.mkdir(parents=True, exist_ok=True)
    for name, content in make_sample(args.seed, india_today()).files().items():
        (target / name).write_bytes(content)
        print(target / name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
