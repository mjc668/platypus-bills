"""Tests for Afterpay split-payment detection, drafting, deduplication, and ad-hoc confirm."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from email.message import EmailMessage
from unittest.mock import patch

from app.core.config import settings
from app.models.bill import BillTemplate, PaymentInstance
from app.models.import_draft import ImportDraft, ImportStatus
from app.models.user import User
from app.services import app_settings
from app.services.afterpay_parser import (
    parse_afterpay,
    parse_afterpay_installments_payload,
    parse_afterpay_orders_text,
)
from app.services.bill_extract import extract_document_items
from app.services.bill_import import _message_drafts
from app.services.llm import LlmConfig, LlmError
from app.services.recurrence import (
    ensure_current_period_instances,
    generate_future_instances,
)
from tests.conftest import auth, register_and_login

REF_DATE = date(2026, 12, 1)


def _png_bytes(tag: str) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + tag.encode("utf-8")


def _upload(client, token: str, data: bytes, name: str = "split.png"):
    return client.post(
        "/import/upload",
        files={"file": (name, data, "image/png")},
        headers=auth(token),
    )


def _split_target_payload() -> dict:
    """25% down on purchase day (Tue 1 Dec), then 3 fortnightly Sundays."""
    return {
        "provider": None,
        "amount": None,
        "currency": "AUD",
        "due_date": None,
        "period": None,
        "confidence": 0.95,
        "installments": [
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Tue, 1 Dec",
                "installment_number": 1,
                "total_installments": 4,
                "installment_label": "1 of 4",
                "down_payment_percent": 25,
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 6 Dec",
                "installment_number": 2,
                "total_installments": 4,
                "installment_label": "2 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 20 Dec",
                "installment_number": 3,
                "total_installments": 4,
                "installment_label": "3 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "3 Jan, 2027",
                "installment_number": 4,
                "total_installments": 4,
                "installment_label": "4 of 4",
            },
        ],
    }


SPLIT_EMAIL_HTML = """<!DOCTYPE HTML>
<html>
<body>
<div class="container">
    <h3>Thank you for choosing Afterpay!</h3>
    <p>Your order with <strong>Target Australia</strong> is confirmed.</p>
    <div>
        <h3>Your payment schedule</h3>
        <div>
            <h5><strong>FIRST PAYMENT (25% due today)</strong></h5>
            <h4 automation_id="email-payment1-amount">$25.00</h4>
            <p automation_id="email-payment1-date">DUE DATE: Tue, 01/12/2026</p>
            <p automation_id="email-payment1-status">Paid today</p>
        </div>
        <div>
            <h5><strong>SECOND PAYMENT</strong></h5>
            <h4 automation_id="email-payment2-amount">$25.00</h4>
            <p automation_id="email-payment2-date">DUE DATE: Sun, 06/12/2026</p>
            <p automation_id="email-payment2-status">&nbsp;</p>
        </div>
        <div>
            <h5><strong>THIRD PAYMENT</strong></h5>
            <h4 automation_id="email-payment3-amount">$25.00</h4>
            <p automation_id="email-payment3-date">DUE DATE: Sun, 20/12/2026</p>
            <p automation_id="email-payment3-status">&nbsp;</p>
        </div>
        <div>
            <h5><strong>FOURTH PAYMENT</strong></h5>
            <h4 automation_id="email-payment4-amount">$25.00</h4>
            <p automation_id="email-payment4-date">DUE DATE: Sun, 03/01/2027</p>
            <p automation_id="email-payment4-status">&nbsp;</p>
        </div>
        <div class="subcontainer">
            <p><span><strong>Retailer:</strong></span><span automation_id="email-retailer">&nbsp;Target Australia</span></p>
            <p><span><strong>Afterpay order number:</strong></span><span automation_id="email-ordernumber">&nbsp;2026120101</span></p>
            <h3 automation_id="email-order-total">Total&nbsp;&nbsp;$100.00</h3>
        </div>
    </div>
</div>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Unit: parser split-payment detection
# ---------------------------------------------------------------------------


def test_parse_payload_detects_tuesday_down_payment_then_fortnightly_sundays():
    rows = parse_afterpay_installments_payload(
        _split_target_payload(), reference_date=REF_DATE
    )
    assert len(rows) == 4
    assert [r.due_date for r in rows] == [
        date(2026, 12, 1),
        date(2026, 12, 6),
        date(2026, 12, 20),
        date(2027, 1, 3),
    ]

    down_meta = rows[0].to_meta()
    assert down_meta["installment_label"] == "1 of 4"
    assert down_meta["remaining_installments"] == 3
    assert down_meta["interval_count"] == 2
    sp0 = down_meta["split_payment"]
    assert sp0["role"] == "down_payment"
    assert sp0["installment_label"] == "1 of 4"
    assert sp0["order_total"] == 100.0
    assert sp0["first_payment"] == {
        "amount": 25.0,
        "percentage": 25.0,
        "due_date": "2026-12-01",
        "weekday": "Tuesday",
        "cadence": "purchase_day",
    }
    assert sp0["subsequent_payments"] == {
        "count": 3,
        "amount": 25.0,
        "remainder_amount": 75.0,
        "cadence": "fortnightly",
        "interval_count": 2,
        "weekday": "Sunday",
        "dates": ["2026-12-06", "2026-12-20", "2027-01-03"],
    }
    assert sp0["uncertain"] is False
    assert sp0["uncertainty_reason"] is None
    assert sp0["confirmed_by_user"] is False
    assert "warnings" not in down_meta

    for idx, row in enumerate(rows[1:], start=2):
        meta = row.to_meta()
        assert meta["installment_label"] == f"{idx} of 4"
        assert meta["split_payment"]["role"] == "subsequent"
        assert meta["split_payment"]["installment_label"] == f"{idx} of 4"
        assert meta["split_payment"]["first_payment"]["due_date"] == "2026-12-01"
        assert meta["split_payment"]["subsequent_payments"]["cadence"] == "fortnightly"
        assert meta["split_payment"]["uncertain"] is False


def test_parse_payload_detects_weekly_subsequent_sunday_cadence():
    payload = {
        "installments": [
            {
                "merchant": "Kmart",
                "amount": 30.00,
                "due_date": "Wed, 2 Dec",
                "installment_label": "1 of 4",
            },
            {
                "merchant": "Kmart",
                "amount": 30.00,
                "due_date": "Sun, 6 Dec",
                "installment_label": "2 of 4",
            },
            {
                "merchant": "Kmart",
                "amount": 30.00,
                "due_date": "Sun, 13 Dec",
                "installment_label": "3 of 4",
            },
            {
                "merchant": "Kmart",
                "amount": 30.00,
                "due_date": "Sun, 20 Dec",
                "installment_label": "4 of 4",
            },
        ]
    }
    rows = parse_afterpay_installments_payload(payload, reference_date=REF_DATE)
    assert len(rows) == 4
    meta = rows[0].to_meta()
    assert meta["interval_count"] == 1
    sp = meta["split_payment"]
    assert sp["role"] == "down_payment"
    assert sp["first_payment"]["percentage"] == 25.0
    assert sp["first_payment"]["weekday"] == "Wednesday"
    assert sp["subsequent_payments"]["cadence"] == "weekly"
    assert sp["subsequent_payments"]["interval_count"] == 1
    assert sp["subsequent_payments"]["weekday"] == "Sunday"
    assert sp["uncertain"] is False


def test_parse_payload_detects_unequal_percentage_down_payment():
    payload = {
        "installments": [
            {
                "merchant": "JB Hi-Fi",
                "amount": 80.00,
                "due_date": "Tue, 1 Dec",
                "installment_label": "1 of 4",
            },
            {
                "merchant": "JB Hi-Fi",
                "amount": 40.00,
                "due_date": "Sun, 6 Dec",
                "installment_label": "2 of 4",
            },
            {
                "merchant": "JB Hi-Fi",
                "amount": 40.00,
                "due_date": "Sun, 20 Dec",
                "installment_label": "3 of 4",
            },
            {
                "merchant": "JB Hi-Fi",
                "amount": 40.00,
                "due_date": "3 Jan, 2027",
                "installment_label": "4 of 4",
            },
        ]
    }
    rows = parse_afterpay_installments_payload(payload, reference_date=REF_DATE)
    assert len(rows) == 4
    sp = rows[0].to_meta()["split_payment"]
    assert sp["order_total"] == 200.0
    assert sp["first_payment"]["amount"] == 80.0
    assert sp["first_payment"]["percentage"] == 40.0
    assert sp["subsequent_payments"]["amount"] == 40.0
    assert sp["subsequent_payments"]["remainder_amount"] == 120.0
    assert sp["subsequent_payments"]["cadence"] == "fortnightly"
    assert sp["uncertain"] is False


def test_parse_flat_equal_fortnightly_schedule_stays_non_split():
    """Standard flat Afterpay (all Sundays, 14 days apart) must not be flagged as split."""
    payload = {
        "installments": [
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 6 Dec",
                "installment_label": "1 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 20 Dec",
                "installment_label": "2 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "3 Jan, 2027",
                "installment_label": "3 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "17 Jan, 2027",
                "installment_label": "4 of 4",
            },
        ]
    }
    rows = parse_afterpay_installments_payload(payload, reference_date=REF_DATE)
    assert len(rows) == 4
    for row in rows:
        assert row.split_payment is None
        assert "split_payment" not in row.to_meta()


def test_parse_mixed_screenshot_annotates_only_split_merchant():
    payload = {
        "installments": [
            *_split_target_payload()["installments"],
            {
                "merchant": "eBay",
                "amount": 64.58,
                "due_date": "Sun, 20 Dec",
                "installment_label": "3 of 4",
            },
        ]
    }
    rows = parse_afterpay_installments_payload(payload, reference_date=REF_DATE)
    assert len(rows) == 5
    target_rows = [r for r in rows if r.merchant == "Target"]
    ebay_rows = [r for r in rows if r.merchant == "eBay"]
    assert len(target_rows) == 4
    assert all(r.split_payment is not None for r in target_rows)
    assert len(ebay_rows) == 1
    assert ebay_rows[0].split_payment is None
    assert "split_payment" not in ebay_rows[0].to_meta()


def test_parse_ocr_single_order_split_schedule():
    ocr_text = """
    Your orders
    Target
    1 of 4 • Tue, 1 Dec • 25% due today
    $25.00
    2 of 4 • Sun, 6 Dec
    $25.00
    3 of 4 • Sun, 20 Dec
    $25.00
    4 of 4 • 3 Jan, 2027
    $25.00
    """
    rows = parse_afterpay_orders_text(ocr_text, reference_date=REF_DATE)
    assert len(rows) == 4
    assert all(r.merchant == "Target" for r in rows)
    assert [r.due_date for r in rows] == [
        date(2026, 12, 1),
        date(2026, 12, 6),
        date(2026, 12, 20),
        date(2027, 1, 3),
    ]
    assert rows[0].split_payment is not None
    assert rows[0].split_payment.role == "down_payment"
    assert rows[0].split_payment.first_payment_percentage == Decimal("25.00")
    assert rows[0].split_payment.subsequent_cadence == "fortnightly"
    assert rows[0].split_payment.subsequent_weekday == "Sunday"
    assert rows[1].split_payment is not None
    assert rows[1].split_payment.role == "subsequent"


def test_two_phase_ocr_email_screenshot_produces_split_installment_rows():
    ocr_email = """
    Thank you for choosing Afterpay!
    Your order with Target Australia is confirmed.
    Afterpay order number: 2026120101
    FIRST PAYMENT (25% due today) $25.00 DUE DATE: Tue, 01/12/2026
    SECOND PAYMENT $25.00 DUE DATE: Sun, 06/12/2026
    THIRD PAYMENT $25.00 DUE DATE: Sun, 20/12/2026
    FOURTH PAYMENT $25.00 DUE DATE: Sun, 03/01/2027
    Total $100.00
    """
    config = LlmConfig(provider="ollama", base_url="http://ollama.test", model="gemma4")
    with (
        patch(
            "app.services.bill_extract.generate_json",
            side_effect=LlmError("vision json failed"),
        ),
        patch("app.services.bill_extract.generate_text", return_value=ocr_email),
    ):
        doc = extract_document_items(
            _png_bytes("email-screenshot"),
            config=config,
            content_type="image/png",
            filename="afterpay-email.png",
            reference_date=REF_DATE,
        )

    assert doc.bill is None
    assert len(doc.bnpl_installments) == 4
    assert doc.bnpl_installments[0].due_date == date(2026, 12, 1)
    assert doc.bnpl_installments[0].split_payment is not None
    assert doc.bnpl_installments[0].split_payment.role == "down_payment"
    assert doc.bnpl_installments[1].split_payment is not None
    assert doc.bnpl_installments[1].split_payment.role == "subsequent"
    assert doc.bnpl_installments[1].due_date == date(2026, 12, 6)


def test_parse_afterpay_html_detects_split_payment_and_keeps_flat_unchanged():
    from tests.test_afterpay_parser import SAMPLE_HTML

    flat = parse_afterpay(SAMPLE_HTML, reference_date=date(2026, 11, 1))
    assert flat is not None
    assert flat.split_payment is None

    split = parse_afterpay(SPLIT_EMAIL_HTML, reference_date=REF_DATE)
    assert split is not None
    assert split.split_payment is not None
    assert split.split_payment.first_payment_percentage == Decimal("25.00")
    assert split.split_payment.subsequent_cadence == "fortnightly"
    assert split.split_payment.subsequent_weekday == "Sunday"
    assert split.split_payment.uncertain is False

    rows = split.to_installment_rows()
    assert len(rows) == 4
    assert rows[0].split_payment is not None
    assert rows[0].split_payment.role == "down_payment"
    assert all(
        r.split_payment is not None and r.split_payment.role == "subsequent"
        for r in rows[1:]
    )


def test_uncertain_split_detections_are_flagged_for_human_confirmation():
    # 1. Partial window (only 1 of 4 and 2 of 4 visible -> subsequent cadence unknown)
    partial = {
        "installments": [
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Tue, 1 Dec",
                "installment_label": "1 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 6 Dec",
                "installment_label": "2 of 4",
            },
        ]
    }
    rows_partial = parse_afterpay_installments_payload(partial, reference_date=REF_DATE)
    assert len(rows_partial) == 2
    meta_p = rows_partial[0].to_meta()
    assert meta_p["split_payment"]["uncertain"] is True
    assert meta_p["split_payment"]["uncertainty_reason"]
    assert meta_p.get("warnings")

    # 2. Irregular subsequent spacing
    irregular = {
        "installments": [
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Tue, 1 Dec",
                "installment_label": "1 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 6 Dec",
                "installment_label": "2 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Wed, 16 Dec",
                "installment_label": "3 of 4",
            },
        ]
    }
    rows_irr = parse_afterpay_installments_payload(irregular, reference_date=REF_DATE)
    assert len(rows_irr) == 3
    meta_i = rows_irr[0].to_meta()
    assert meta_i["split_payment"]["uncertain"] is True
    assert meta_i["split_payment"]["subsequent_payments"]["cadence"] == "irregular"
    assert meta_i.get("warnings")

    # 3. Unequal first payment on same weekday (no cadence shift)
    unequal_same_day = {
        "installments": [
            {
                "merchant": "Target",
                "amount": 60.00,
                "due_date": "Sun, 6 Dec",
                "installment_label": "1 of 4",
            },
            {
                "merchant": "Target",
                "amount": 20.00,
                "due_date": "Sun, 20 Dec",
                "installment_label": "2 of 4",
            },
            {
                "merchant": "Target",
                "amount": 20.00,
                "due_date": "3 Jan, 2027",
                "installment_label": "3 of 4",
            },
            {
                "merchant": "Target",
                "amount": 20.00,
                "due_date": "17 Jan, 2027",
                "installment_label": "4 of 4",
            },
        ]
    }
    rows_uneq = parse_afterpay_installments_payload(
        unequal_same_day, reference_date=REF_DATE
    )
    assert len(rows_uneq) == 4
    meta_u = rows_uneq[0].to_meta()
    assert meta_u["split_payment"]["uncertain"] is True
    assert meta_u["split_payment"]["first_payment"]["percentage"] == 50.0
    assert meta_u.get("warnings")

    # 4. Stated percentage disagrees with computed amount
    mismatch = _split_target_payload()
    mismatch["installments"][0]["down_payment_percent"] = 50
    rows_mis = parse_afterpay_installments_payload(mismatch, reference_date=REF_DATE)
    meta_m = rows_mis[0].to_meta()
    assert meta_m["split_payment"]["uncertain"] is True
    assert meta_m.get("warnings")


# ---------------------------------------------------------------------------
# Unit & E2E: upload -> separate pending drafts -> dedupe -> ad-hoc confirm
# ---------------------------------------------------------------------------


def test_e2e_split_payment_upload_and_adhoc_confirm(client_db):
    """Upload split-payment screenshot -> 4 separate pending drafts (down payment +
    subsequent), never summed, no auto-confirm; confirming each with ad_hoc=true
    creates 4 separate ad-hoc PaymentInstances with bill_id NULL."""
    client, db = client_db
    token = register_and_login(client, "split_e2e@test.com")
    user = db.query(User).filter(User.email == "split_e2e@test.com").one()

    acc = client.post(
        "/bank-accounts", json={"name": "Everyday"}, headers=auth(token)
    ).json()

    with (
        patch.object(settings, "ollama_base_url", "http://ollama.test"),
        patch("app.services.bill_import.user_today", return_value=REF_DATE),
        patch(
            "app.services.bill_extract.generate_json",
            return_value=_split_target_payload(),
        ),
    ):
        resp = _upload(client, token, _png_bytes("split-order-1"), name="target.png")

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert len(body["drafts"]) == 4
    assert body["skipped_duplicates"] == 0

    pending = client.get("/import/drafts?status=pending", headers=auth(token)).json()
    confirmed = client.get(
        "/import/drafts?status=confirmed", headers=auth(token)
    ).json()
    assert len(pending) == 4
    assert confirmed == []

    # Never a single summed $100 draft, and zero auto-confirmed PaymentInstances.
    amounts = [Decimal(d["amount"]) for d in pending]
    assert Decimal("100.00") not in amounts
    assert amounts == [Decimal("25.00")] * 4
    assert db.query(PaymentInstance).count() == 0
    assert db.query(BillTemplate).count() == 0

    # Unique per-row source_ref
    db_drafts = db.query(ImportDraft).order_by(ImportDraft.due_date).all()
    assert len({d.source_ref for d in db_drafts}) == 4
    assert all(":afterpay:" in d.source_ref for d in db_drafts)
    assert all(d.provider == "Afterpay: Target" for d in db_drafts)
    assert all(d.status == ImportStatus.pending for d in db_drafts)

    # Confirm all 4 drafts as separate ad-hoc payments
    created_ids: list[int] = []
    for idx, draft in enumerate(db_drafts):
        payload = {"ad_hoc": True}
        if idx == 0:
            payload["account_id"] = acc["id"]
        r_conf = client.post(
            f"/import/drafts/{draft.id}/confirm",
            json=payload,
            headers=auth(token),
        )
        assert r_conf.status_code == 200, r_conf.text
        res = r_conf.json()
        assert res["bill_id"] is None
        assert res["created_instance"] is True
        created_ids.append(res["instance_id"])

    assert len(set(created_ids)) == 4
    instances = (
        db.query(PaymentInstance)
        .filter(PaymentInstance.user_id == user.id)
        .order_by(PaymentInstance.due_date)
        .all()
    )
    assert len(instances) == 4
    assert [i.due_date for i in instances] == [
        date(2026, 12, 1),
        date(2026, 12, 6),
        date(2026, 12, 20),
        date(2027, 1, 3),
    ]
    assert all(i.bill_id is None for i in instances)
    assert all(i.label == "Target" for i in instances)
    assert all(i.amount == Decimal("25.00") for i in instances)
    assert all(i.amount_estimated is False for i in instances)
    assert instances[0].account_id == acc["id"]
    assert instances[1].account_id is None

    # Split metadata stays intact and inert (recurrence never generates extra instances)
    db.refresh(db_drafts[0])
    assert db_drafts[0].meta is not None
    assert db_drafts[0].meta["split_payment"]["role"] == "down_payment"
    ensure_current_period_instances(db, "2026-12", user.id)
    gen_created, _ = generate_future_instances(
        db, user.id, months=3, today=date(2026, 12, 1)
    )
    assert gen_created == 0
    assert db.query(PaymentInstance).count() == 4


def test_split_payment_reupload_same_screenshot_creates_no_new_drafts(client_db):
    client, db = client_db
    token = register_and_login(client, "split_reupload@test.com")
    img = _png_bytes("split-same-bytes")

    with (
        patch.object(settings, "ollama_base_url", "http://ollama.test"),
        patch("app.services.bill_import.user_today", return_value=REF_DATE),
        patch(
            "app.services.bill_extract.generate_json",
            return_value=_split_target_payload(),
        ) as mock_gen,
    ):
        r1 = _upload(client, token, img, name="shot1.png")
        assert r1.status_code == 201, r1.text
        assert len(r1.json()["drafts"]) == 4
        assert mock_gen.call_count == 1

        r2 = _upload(client, token, img, name="shot1-dup.png")
        assert r2.status_code == 409
        assert mock_gen.call_count == 1

    assert db.query(ImportDraft).count() == 4


def test_split_payment_overlapping_screenshots_create_only_new_instalments(client_db):
    client, db = client_db
    token = register_and_login(client, "split_overlap@test.com")

    all_rows = _split_target_payload()["installments"]
    shot1 = {"installments": all_rows[:3]}  # 1 of 4, 2 of 4, 3 of 4
    shot2 = {
        "installments": all_rows[1:]
    }  # 2 of 4, 3 of 4, 4 of 4 (row indices shift!)

    with (
        patch.object(settings, "ollama_base_url", "http://ollama.test"),
        patch("app.services.bill_import.user_today", return_value=REF_DATE),
    ):
        with patch("app.services.bill_extract.generate_json", return_value=shot1):
            r1 = _upload(client, token, _png_bytes("split-w1"), name="w1.png")
        assert r1.status_code == 201, r1.text
        assert len(r1.json()["drafts"]) == 3

        with patch("app.services.bill_extract.generate_json", return_value=shot2):
            r2 = _upload(client, token, _png_bytes("split-w2"), name="w2.png")
        assert r2.status_code == 201, r2.text
        body2 = r2.json()
        assert len(body2["drafts"]) == 1
        assert body2["skipped_duplicates"] == 2
        assert body2["drafts"][0]["due_date"] == "2027-01-03"
        assert body2["drafts"][0]["meta"]["installment_label"] == "4 of 4"

    assert db.query(ImportDraft).count() == 4


def test_split_payment_dedupes_against_existing_adhoc_payment_instance(client_db):
    """Existing ad-hoc PaymentInstance (bill_id=NULL, label='Target') flags matching draft."""
    client, db = client_db
    token = register_and_login(client, "split_adhoc_dedupe@test.com")
    user = db.query(User).filter(User.email == "split_adhoc_dedupe@test.com").one()

    existing_pi = PaymentInstance(
        bill_id=None,
        user_id=user.id,
        label="Target",
        period="2026-12",
        due_date=date(2026, 12, 1),
        amount=Decimal("25.00"),
        amount_estimated=False,
    )
    db.add(existing_pi)
    db.commit()
    db.refresh(existing_pi)

    with (
        patch.object(settings, "ollama_base_url", "http://ollama.test"),
        patch("app.services.bill_import.user_today", return_value=REF_DATE),
        patch(
            "app.services.bill_extract.generate_json",
            return_value=_split_target_payload(),
        ),
    ):
        resp = _upload(client, token, _png_bytes("split-vs-pi"), name="vs_pi.png")

    assert resp.status_code == 201, resp.text
    drafts = resp.json()["drafts"]
    assert len(drafts) == 4
    down_draft = next(d for d in drafts if d["due_date"] == "2026-12-01")
    assert down_draft["meta"]["possible_duplicate"] is True
    assert any(
        f"payment instance #{existing_pi.id}" in w
        for w in down_draft["meta"]["warnings"]
    )
    other_drafts = [d for d in drafts if d["due_date"] != "2026-12-01"]
    assert all(not d["meta"].get("possible_duplicate") for d in other_drafts)


def test_split_payment_email_produces_separate_drafts_and_dedupes_repoll(client_db):
    """Split-payment email creates 4 separate pending drafts with unique
    email:<message_id>:afterpay:<row_index> refs; re-poll creates none;
    standard flat Afterpay emails keep existing single-draft behaviour."""
    client, db = client_db
    register_and_login(client, "split_email@test.com")
    user = db.query(User).filter(User.email == "split_email@test.com").one()
    app_settings.set_value(db, app_settings.IMAP_AFTERPAY_ENABLED_KEY, "1")

    msg = EmailMessage()
    msg["From"] = "orders@afterpay.com"
    msg["Message-ID"] = "<split-20261201@afterpay.test>"
    msg["Subject"] = "Your order with Target Australia is confirmed"
    msg.set_content("Plain text fallback")
    msg.add_alternative(SPLIT_EMAIL_HTML, subtype="html")
    raw = msg.as_bytes()

    with patch("app.services.bill_import.user_today", return_value=REF_DATE):
        drafts, skipped = _message_drafts(db, user, raw)

    assert skipped == 0
    assert len(drafts) == 4
    assert [d.due_date for d in drafts] == [
        date(2026, 12, 1),
        date(2026, 12, 6),
        date(2026, 12, 20),
        date(2027, 1, 3),
    ]
    assert [d.source_ref for d in drafts] == [
        "email:<split-20261201@afterpay.test>:afterpay:0",
        "email:<split-20261201@afterpay.test>:afterpay:1",
        "email:<split-20261201@afterpay.test>:afterpay:2",
        "email:<split-20261201@afterpay.test>:afterpay:3",
    ]
    assert all(d.provider == "Afterpay: Target Australia" for d in drafts)
    assert all(d.status == ImportStatus.pending for d in drafts)
    assert drafts[0].meta["split_payment"]["role"] == "down_payment"
    assert drafts[1].meta["split_payment"]["role"] == "subsequent"
    assert drafts[0].meta["order_id"] == "2026120101"

    # Re-polling the same split-payment email creates no new drafts
    with patch("app.services.bill_import.user_today", return_value=REF_DATE):
        again, skipped_again = _message_drafts(db, user, raw)
    assert again == []
    assert skipped_again == 4
    assert db.query(ImportDraft).count() == 4


def test_split_payment_draft_refuses_recurring_template_confirm_and_matches_provider(
    client_db,
):
    """Split-payment drafts match 'Afterpay: Target' template for visibility, refuse
    recurring template confirm with 409, and confirm cleanly as ad-hoc."""
    client, db = client_db
    token = register_and_login(client, "split_guard@test.com")

    r_bill = client.post(
        "/bills",
        json={
            "name": "Afterpay: Target",
            "category": "other",
            "frequency": "weekly",
            "interval_count": 2,
            "max_occurrences": 4,
            "start_date": "2027-02-07",
            "amount": "25.00",
            "currency": "AUD",
        },
        headers=auth(token),
    )
    assert r_bill.status_code == 201, r_bill.text
    bill_id = r_bill.json()["id"]

    with (
        patch.object(settings, "ollama_base_url", "http://ollama.test"),
        patch("app.services.bill_import.user_today", return_value=REF_DATE),
        patch(
            "app.services.bill_extract.generate_json",
            return_value=_split_target_payload(),
        ),
    ):
        resp = _upload(client, token, _png_bytes("split-guard"), name="guard.png")
    assert resp.status_code == 201, resp.text
    drafts = resp.json()["drafts"]
    assert all(d["matched_bill_id"] == bill_id for d in drafts)

    # Recurring template confirmation is rejected (409)
    r_conflict = client.post(
        f"/import/drafts/{drafts[0]['id']}/confirm",
        json={"bill_id": bill_id, "ad_hoc": False},
        headers=auth(token),
    )
    assert r_conflict.status_code == 409

    # Ad-hoc confirmation succeeds with bill_id NULL
    r_ok = client.post(
        f"/import/drafts/{drafts[0]['id']}/confirm",
        json={"ad_hoc": True},
        headers=auth(token),
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["bill_id"] is None


def test_parse_sunday_purchase_then_next_sunday_and_fortnightly_detects_gap_shift():
    """Purchased on Sunday, 2nd payment 7 days later, then fortnightly Sundays -> split."""
    payload = {
        "installments": [
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 6 Dec",
                "installment_label": "1 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 13 Dec",
                "installment_label": "2 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "Sun, 27 Dec",
                "installment_label": "3 of 4",
            },
            {
                "merchant": "Target",
                "amount": 25.00,
                "due_date": "10 Jan, 2027",
                "installment_label": "4 of 4",
            },
        ]
    }
    rows = parse_afterpay_installments_payload(payload, reference_date=REF_DATE)
    assert len(rows) == 4
    sp = rows[0].to_meta()["split_payment"]
    assert sp["role"] == "down_payment"
    assert sp["subsequent_payments"]["cadence"] == "fortnightly"
    assert sp["uncertain"] is False
