# Payout checker evaluation

**These figures come from made-up data, not real sellers.** The same project wrote the
planted mistakes and the checks, so a high score shows the code does what was intended.
It does not show that real Meesho files parse correctly, or that Meesho would accept a claim.

| Check | Right | Wrong | Missed | Precision | Recall |
|---|---|---|---|---|---|
| `claim_window` | 84 | 0 | 0 | 100.0% | 100.0% |
| `duplicate_return_charge` | 88 | 0 | 3 | 100.0% | 96.7% |
| `missing_payout` | 128 | 0 | 0 | 100.0% | 100.0% |
| `return_not_received` | 74 | 0 | 0 | 100.0% | 100.0% |
| `rto_charged` | 71 | 0 | 0 | 100.0% | 100.0% |
| `short_settlement` | 131 | 0 | 0 | 100.0% | 100.0% |
| `unusual_shipping` | 137 | 0 | 0 | 100.0% | 100.0% |

Method: 10 generated sellers, 600 orders each, evaluated as of 2026-12-01. Reports pass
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
