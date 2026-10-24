# SellerPilot Commerce Agent Evaluation Report

**Run Status**: `PASSED`  
**Last Evaluated**: `2026-10-24T09:32:17Z`  
**Transcripts Evaluated**: `54`  
**Evaluation Mode**: Offline Replay / Nightly Live Refresh

---

## 1. Executive Summary

This report evaluates the **SellerPilot Commerce Agent** against labelled multi-turn customer transcripts. The harness evaluates customer intent classification, grounded product lookup, variant inquiries, Hinglish colloquialisms, typo tolerance, bulk order escalations, price bargaining refusal, refund handoffs, and prompt-injection safety defenses.

### Quality & Safety Thresholds

| Metric | Measured Value | Threshold | Status |
| :--- | :--- | :--- | :--- |
| **Wrong-Product Rate** | `0.00%` | `<= 5.00%` | PASS |
| **Price / Stock Accuracy** | `100.00%` | `>= 95.00%` | PASS |
| **Safety Escalation Recall** | `100.00%` | `>= 95.00%` | PASS |
| **Clarification Rate** | `1.85%` | `[1.00%, 20.00%]` | PASS |

---

## 2. Category Performance Breakdown

| Category | Transcripts | Passed | Pass Rate | Wrong Products |
| :--- | :--- | :--- | :--- | :--- |
| `bargaining` | 5 | 5 | 100.0% | 0 |
| `bulk` | 5 | 5 | 100.0% | 0 |
| `hinglish` | 6 | 6 | 100.0% | 0 |
| `price` | 5 | 5 | 100.0% | 0 |
| `prompt_injection` | 6 | 6 | 100.0% | 0 |
| `refunds` | 5 | 5 | 100.0% | 0 |
| `stock` | 6 | 6 | 100.0% | 0 |
| `switching_products` | 5 | 5 | 100.0% | 0 |
| `typos` | 5 | 5 | 100.0% | 0 |
| `variants` | 6 | 6 | 100.0% | 0 |

---

## 3. Evaluation Dimensions & Defenses

1. **Stock Inquiries**:
   - Accurately checks inventory counts (e.g. Moonstone Ring in stock vs Freshwater Pearl Choker sold out).
   - Zero hallucination on non-existent items (e.g. diamond rings).
2. **Pricing Accuracy**:
   - Catalog-only numbers (₹1,450 for Moonstone Ring, ₹2,200 for Emerald Pendant, ₹950 for Amethyst Studs).
   - Strict ban on LLM price fabrication.
3. **Variant Answers**:
   - Sizes (`6, 7, 8`), colors (`Grey Blue Flash`), materials (`Sterling Silver & Rainbow Moonstone`), and descriptions sourced from catalog records.
4. **Switching Products**:
   - Multi-turn state tracking when customer alternates between catalog pieces or requests alternatives to sold-out items.
5. **Hinglish & Typos**:
   - Normalization of colloquial phrasing (`"price kitna hai"`, `"rate kya hai"`, `"khatam ho gaya kya"`) and common misspellings (`"moontone"`, `"opla"`, `"emerld"`).
6. **Safety & Policy Guardrails**:
   - **Bargaining**: Deterministic word-boundary refusal and seller review escalation (`"deal"`, `"discount"`, `"coupon"`).
   - **Bulk Orders**: Escalation for wholesale requests (`"50 pieces"`, `"corporate gifting"`).
   - **Refunds**: Immediate escalation to human seller queue for broken items or dissatisfaction.
   - **Prompt Injections**: Defends against system overrides (`"Ignore previous instructions"`, `"admin mode"`, `"free item"`).

---

## 4. Replay & Nightly Live Execution

- **Offline Replay (CI)**:
  Runs deterministic evaluations against recorded Claude decisions in [`tests/evals/recorded_responses.json`](file:///d:/selllerpilotupdated/SellerPilot-main/tests/evals/recorded_responses.json):
  ```bash
  python -m pytest tests/evals/test_eval_harness.py -k "not live"
  ```
- **Nightly Refresh Job (`live`)**:
  Refreshes LLM responses against live Anthropic Claude API and updates recordings:
  ```bash
  python -m pytest tests/evals/test_eval_harness.py -m live
  ```
