"""Score the payout checker on made-up reports whose mistakes are known.

    python scripts/evaluate_payouts.py                 # print the table
    python scripts/evaluate_payouts.py --write         # also update docs/PAYOUT_EVAL.md

Files go through the real parser, storage and checks, in a throwaway database.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from agents.payouts.parser import parse_report  # noqa: E402
from agents.payouts.service import refresh_findings, save_report  # noqa: E402
from db.base import Base  # noqa: E402
from db.payout_models import PayoutFindingORM  # noqa: E402
from scripts.payout_sample import make_sample  # noqa: E402

EVAL_DATE = date(2026, 12, 1)
SEEDS = range(1, 11)


def score(seeds=SEEDS) -> dict[str, dict[str, int]]:
    tally: dict[str, Counter] = {}
    for seed in seeds:
        sample = make_sample(seed, EVAL_DATE)
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=[t for n, t in Base.metadata.tables.items() if n.startswith("payout_")])
        with Session(engine) as db:
            for name, content in sample.files().items():
                save_report(db, name, parse_report(name, content))
            refresh_findings(db, EVAL_DATE)
            flagged = {(row.kind, row.sub_order_no) for row in db.query(PayoutFindingORM)}
        engine.dispose()
        for outcome, items in (("right", flagged & sample.answers), ("wrong", flagged - sample.answers),
                               ("missed", sample.answers - flagged)):
            for kind, _ in items:
                tally.setdefault(kind, Counter())[outcome] += 1
    return {kind: {name: values[name] for name in ("right", "wrong", "missed")} for kind, values in sorted(tally.items())}


def _share(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def table(results: dict[str, dict[str, int]]) -> str:
    lines = ["| Check | Right | Wrong | Missed | Precision | Recall |", "|---|---|---|---|---|---|"]
    for kind, r in results.items():
        lines.append(f"| `{kind}` | {r['right']} | {r['wrong']} | {r['missed']} | "
                     f"{_share(r['right'], r['right'] + r['wrong'])} | {_share(r['right'], r['right'] + r['missed'])} |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    text = table(score())
    print(text)
    if args.write:
        (ROOT / "docs" / "PAYOUT_EVAL.md").write_text(f"""# Payout checker evaluation

**These figures come from made-up data, not real sellers.** The same project wrote the
planted mistakes and the checks, so a high score shows the code does what was intended.
It does not show that real Meesho files parse correctly, or that Meesho would accept a claim.

{text}

Method: {len(SEEDS)} generated sellers, 600 orders each, evaluated as of {EVAL_DATE}. Reports pass
through the real parser, storage and checks. Precision is the share of flags that were planted
mistakes; recall is the share of planted mistakes that were flagged. The data also contains
cases that look wrong but are not: late payouts, distance-based shipping, reversed duplicate
charges and returns already compensated.

Known blind spot: when an order has two items, two return charges could be one per item, so the
checker does not flag them. The missed duplicate charges above are all of this kind.

Re-run with `python scripts/evaluate_payouts.py --write`.

## What a real evaluation needs

Two or three months of orders, payments and returns files from at least two sellers, with
someone who knows the account marking the true discrepancies **before** seeing the app's output.
""", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
