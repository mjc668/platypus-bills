# Spec — Afterpay split-payment mechanics (Platybill)

**Status:** new spec; references existing `context/changes/afterpay-image-import/` and `context/changes/accounts-requirements/`.
**Context:** Platybill (this repo). Follow repo conventions in `context/changes/`; place under `context/changes/afterpay-split-payment/`.

---

## The problem, observed against the live instance

The current Afterpay model does not capture the split-payment pattern. Some items need **25% up front paid on the purchase day** (e.g. Tuesday), then the **second payment lands on the next Sunday**. The image-import spec produces one draft per instalment with merchant/amount/due date + "n of 4" counter, and the adhoc-confirm spec treats cadence metadata as descriptive only — but neither distinguishes the split-payment structure: first payment on purchase day + percentage down, then subsequent payments across a different cadence.

The parser (`backend/app/services/afterpay_parser.py`) returns flat per-instalment rows; the confirm path (`POST /api/import/drafts/{id}/confirm`) produces ad-hoc payments with `bill_id NULL`, `label` from merchant, `amount`, `due_date`. So the split-payment structure (down payment % + day-of date, then remainder across Sundays) is not modelled.

## Goal

An uploaded image or email of an Afterpay split-payment produces **separate drafts**: one for the down payment (percentage, purchase-day date), and one or more for subsequent payments (remainder, different cadence, e.g. Sundays). Never a single summed draft. The confirm path produces separate ad-hoc payments for each.

## Requirements

1. **Detect the split-payment pattern.** If the parser sees a first instalment with a percentage down payment and purchase-day date, followed by subsequent instalments with a different cadence (e.g. Sundays), treat it as a split-payment. Otherwise keep the existing flat per-instalment behaviour untouched.
2. **Separate drafts.** One draft for the down payment (percentage, purchase-day date), one or more drafts for subsequent payments (remainder, cadence, dates). Never aggregate. Provider naming matches the existing convention (`Afterpay: <merchant>`) so the matcher can line rows up with templates such as `Afterpay: Target`.
3. **Unique source_ref per row** — e.g. `upload:{file_hash}:afterpay:{row_index}` or `email:{message_id}:afterpay:{row_index}`. The existing unique constraint is global; a re-upload must not create a second copy of the same instalment, and must not be silently suppressed when the row index shifts because the screenshot covers a different window.
4. **Deduplicate against reality.** The same instalment appears on several screenshots as the "n of 4" counter advances and the date window rolls. Match on merchant + amount + due_date against existing drafts and existing payment instances before creating anything.
5. **Carry the split structure in `meta`:** first payment amount/percentage/cadence, subsequent payments cadence/dates, "n of 4" counter. The UI can show it and a later pass can reason about remaining payments.
6. **Confirm path:** separate ad-hoc payments for down payment + subsequent payments. `ad_hoc=true` → create a `PaymentInstance` with `bill_id = NULL`, `label` from the draft's merchant (falling back to `draft.provider`), `account_id` when supplied, `amount`, `due_date`, `amount_estimated = False`. `meta` keeps the split structure for display only; it must never cause instance generation.
7. **No auto-confirm.** Drafts land `pending` and a human confirms — same as today's upload path.

## Explicit constraints

- **No auto-confirm.**
- **Do not touch the email path's behaviour.** It works; this is additive.
- **Do not change the viewport meta, manifest, or anything outside this feature.**

## The hole / verification

The split-payment detection needs verification: it must be checked with an email screenshot or ticked via the user (manual confirmation). The parser should flag uncertain detections for human confirmation rather than auto-confirming. A screenshot or email of a split-payment order should produce separate drafts, but the detection logic needs validation against real examples. Until validated, the detection is unconfirmed.

## Dependency

Per-instalment matching is fixed on `fix/import-instalment-match` (`e507569 fix(import): prefer exact due_date match in _target_instance`), which is **not yet merged**. Branch off that if it is still open, or off `main` with a note that the matching fix must land for confirm to put instalments in the right slots.

## Tests

- Unit: the parser against split-payment examples (down payment %, purchase-day date, subsequent cadence, dates).
- Unit: a re-upload of the same screenshot creates no new drafts.
- Unit: a screenshot that overlaps an earlier one creates only the genuinely new instalments.
- E2E: upload a split-payment screenshot → separate drafts for down payment + subsequent payments, no summed draft, no auto-confirm.

## Deliverable

Failing test first, then the implementation, full suite green, committed on a branch, pushed, CI green. **Do not deploy, do not touch production data, do not mint or use credentials.** Final message: what changed, test results, and anything this spec did not anticipate.