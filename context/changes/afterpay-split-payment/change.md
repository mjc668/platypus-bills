---
change_id: afterpay-split-payment
title: Afterpay split-payment detection, drafting, and ad-hoc confirmation
status: in-progress
created: 2026-12-20
updated: 2026-12-20
---

## Notes

Detect Afterpay split-payment schedules (purchase-day percentage down payment
followed by subsequent instalments on a different cadence, e.g. Sundays) across
uploaded screenshots (vision JSON & two-phase OCR) and Afterpay emails,
producing separate pending `ImportDraft` rows per instalment with full split
structure in `meta`, uncertain detections flagged for human confirmation,
two-tier deduplication (including ad-hoc `PaymentInstance` records), and
separate ad-hoc `PaymentInstance` creation on confirm (`bill_id = NULL`).
See `spec.md` in this directory for full requirements and constraints.
