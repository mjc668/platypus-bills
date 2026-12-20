from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html.parser import HTMLParser
import html
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class InstallmentDetail:
    index: int
    amount: Decimal
    due_date: date
    status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "amount": float(self.amount),
            "due_date": self.due_date.isoformat(),
            "status": self.status,
        }


@dataclass(frozen=True)
class SplitPaymentInfo:
    """Detected Afterpay split-payment structure (purchase-day down payment + subsequent cadence)."""

    role: str  # "down_payment" | "subsequent"
    installment_label: str
    first_payment_amount: Decimal
    first_payment_percentage: Decimal | None
    first_payment_date: date
    first_payment_cadence: str  # "purchase_day"
    subsequent_cadence: (
        str  # "weekly" | "fortnightly" | "monthly" | "single" | "irregular" | "unknown"
    )
    subsequent_interval_count: int | None
    subsequent_weekday: str | None
    subsequent_dates: tuple[date, ...]
    subsequent_count: int
    subsequent_amount: Decimal | None
    remainder_amount: Decimal | None
    order_total: Decimal | None
    uncertain: bool = False
    uncertainty_reason: str | None = None
    confirmed_by_user: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "installment_label": self.installment_label,
            "order_total": (
                float(self.order_total) if self.order_total is not None else None
            ),
            "first_payment": {
                "amount": float(self.first_payment_amount),
                "percentage": (
                    float(self.first_payment_percentage)
                    if self.first_payment_percentage is not None
                    else None
                ),
                "due_date": self.first_payment_date.isoformat(),
                "weekday": self.first_payment_date.strftime("%A"),
                "cadence": self.first_payment_cadence,
            },
            "subsequent_payments": {
                "count": self.subsequent_count,
                "amount": (
                    float(self.subsequent_amount)
                    if self.subsequent_amount is not None
                    else None
                ),
                "remainder_amount": (
                    float(self.remainder_amount)
                    if self.remainder_amount is not None
                    else None
                ),
                "cadence": self.subsequent_cadence,
                "interval_count": self.subsequent_interval_count,
                "weekday": self.subsequent_weekday,
                "dates": [d.isoformat() for d in self.subsequent_dates],
            },
            "uncertain": self.uncertain,
            "uncertainty_reason": self.uncertainty_reason,
            "confirmed_by_user": self.confirmed_by_user,
        }


@dataclass
class ExtractedBnpl:
    merchant: str
    order_id: str
    total_amount: Decimal
    installment_amount: Decimal
    currency: str
    start_date: date
    interval_count: int
    max_occurrences: int
    installments: list[InstallmentDetail]
    type: str = "afterpay"
    warnings: list[str] = field(default_factory=list)
    split_payment: SplitPaymentInfo | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "type": self.type,
            "merchant": self.merchant,
            "order_id": self.order_id,
            "total_amount": float(self.total_amount),
            "installment_amount": float(self.installment_amount),
            "currency": self.currency,
            "start_date": self.start_date.isoformat(),
            "interval_count": self.interval_count,
            "max_occurrences": self.max_occurrences,
            "installments": [i.to_dict() for i in self.installments],
        }
        if self.warnings:
            result["warnings"] = list(self.warnings)
        if self.split_payment is not None:
            result["split_payment"] = self.split_payment.to_dict()
        return result

    def to_installment_rows(self) -> list[BnplInstallmentRow]:
        """Convert parsed email/schedule instalments into per-instalment draft rows."""
        total = max(self.max_occurrences, len(self.installments))
        rows: list[BnplInstallmentRow] = []
        for inst in self.installments:
            label = f"{inst.index} of {total}"
            row_split: SplitPaymentInfo | None = None
            if self.split_payment is not None:
                row_split = replace(
                    self.split_payment,
                    role="down_payment" if inst.index == 1 else "subsequent",
                    installment_label=label,
                )
            rows.append(
                BnplInstallmentRow(
                    merchant=self.merchant,
                    amount=inst.amount.quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    ),
                    due_date=inst.due_date,
                    installment_number=inst.index,
                    total_installments=total,
                    currency=self.currency,
                    warnings=tuple(self.warnings),
                    split_payment=row_split,
                    order_id=self.order_id if self.order_id != "UNKNOWN" else None,
                )
            )
        return rows


class _AutomationIdParser(HTMLParser):
    """HTML parser extracting text from elements with automation_id attributes."""

    def __init__(self) -> None:
        super().__init__()
        self.current_id: str | None = None
        self.data: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for k, v in attrs:
            if k == "automation_id" and v:
                self.current_id = v
                self.data.setdefault(v, "")

    def handle_endtag(self, tag: str) -> None:
        self.current_id = None

    def handle_data(self, data: str) -> None:
        if self.current_id:
            self.data[self.current_id] += data


def is_afterpay_email(from_addr: str, subject: str, body: str = "") -> bool:
    """Check if an email message originated from Afterpay / Clearpay."""
    from_lower = from_addr.lower()
    subject_lower = subject.lower()
    body_lower = body.lower()

    if "afterpay" in from_lower or "clearpay" in from_lower:
        return True
    if "afterpay" in subject_lower:
        return True
    if (
        "afterpay order" in body_lower
        or "thank you for choosing afterpay" in body_lower
    ):
        return True
    return False


def _parse_amount(text: str) -> Decimal | None:
    """Extract numeric amount from string like '$71.50' or 'Total  $286.00'."""
    clean = re.sub(r"[^\d.]", "", text)
    if not clean:
        return None
    try:
        val = Decimal(clean)
        return val if val > 0 else None
    except InvalidOperation:
        return None


def _parse_date(text: str) -> date | None:
    """Parse date from formats like 'Sun, 01/11/2026', '01/11/2026', '2026-11-01'."""
    # Look for DD/MM/YYYY
    match_dmy = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if match_dmy:
        d, m, y = map(int, match_dmy.groups())
        try:
            return date(y, m, d)
        except ValueError:
            pass

    # Look for YYYY-MM-DD
    match_iso = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match_iso:
        y, m, d = map(int, match_iso.groups())
        try:
            return date(y, m, d)
        except ValueError:
            pass

    return None


def parse_afterpay(
    html_body: str,
    text_body: str = "",
    *,
    reference_date: date | None = None,
) -> ExtractedBnpl | None:
    """Extract Afterpay installment plan from HTML or plain-text body."""
    if html_body:
        extracted = _parse_from_html(html_body, reference_date=reference_date)
        if extracted is not None:
            return extracted

    if text_body:
        return _parse_from_text(text_body, reference_date=reference_date)

    return None


def _parse_from_html(
    html_content: str, *, reference_date: date | None = None
) -> ExtractedBnpl | None:
    parser = _AutomationIdParser()
    try:
        parser.feed(html_content)
    except Exception as exc:
        logger.debug("HTMLParser error on email body: %s", exc)

    data = {k: html.unescape(v).strip() for k, v in parser.data.items()}

    # 1. Retailer / Merchant
    merchant = data.get("email-retailer")
    if not merchant:
        # Fallback regex in HTML text
        match = re.search(
            r"Your order with <strong>([^<]+)</strong> is confirmed",
            html_content,
            re.IGNORECASE,
        )
        if match:
            merchant = html.unescape(match.group(1)).strip()

    if not merchant:
        return None

    # Clean merchant name (e.g. remove trailing 'Pty Limited', 'Pty Ltd' if desired, or keep as is)
    merchant = re.sub(r"\s+", " ", merchant).strip()

    # 2. Order number
    order_id = data.get("email-ordernumber")
    if not order_id:
        match = re.search(
            r"Afterpay order number:[^<]*?<[^>]+>([^<]+)</",
            html_content,
            re.IGNORECASE,
        )
        if match:
            order_id = html.unescape(match.group(1)).strip()

    if not order_id:
        # Fallback regex anywhere in text
        match = re.search(r"order number[:\s]+(\d+)", html_content, re.IGNORECASE)
        order_id = match.group(1) if match else "UNKNOWN"

    # 3. Installments
    installments: list[InstallmentDetail] = []
    warnings: list[str] = []
    for i in range(1, 10):
        amount_str = data.get(f"email-payment{i}-amount")
        date_str = data.get(f"email-payment{i}-date")
        status_str = data.get(f"email-payment{i}-status")
        if not amount_str or not date_str:
            break

        amt = _parse_amount(amount_str)
        dt = _parse_date(date_str)
        if dt is not None:
            dt, warn = reconcile_date_weekday(
                dt, date_str, reference_date=reference_date
            )
            if warn:
                warnings.append(warn)
        if amt is not None and dt is not None:
            installments.append(
                InstallmentDetail(
                    index=i,
                    amount=amt,
                    due_date=dt,
                    status=status_str if status_str else None,
                )
            )

    if not installments:
        return None

    # Total amount
    total_str = data.get("email-order-total", "")
    total_amount = _parse_amount(total_str) or sum(
        (i.amount for i in installments), Decimal("0")
    )

    # Split-payment cues from payment 1 block / HTML
    explicit_pct = _extract_down_payment_percent(html_content)
    p1_status = data.get("email-payment1-status", "")
    split_payment = detect_split_payment(
        [
            (inst.index, len(installments), inst.amount, inst.due_date)
            for inst in installments
        ],
        total_amount=total_amount,
        explicit_down_payment_percent=explicit_pct,
        explicit_purchase_day_cue=_has_purchase_day_cue(p1_status),
    )

    # Cadence
    interval_count = 2  # default fortnightly
    if (
        split_payment is not None
        and split_payment.subsequent_interval_count is not None
    ):
        interval_count = split_payment.subsequent_interval_count
    elif len(installments) >= 2:
        diff_days = (installments[1].due_date - installments[0].due_date).days
        if 6 <= diff_days <= 8:
            interval_count = 1  # weekly
        elif 12 <= diff_days <= 16:
            interval_count = 2  # fortnightly

    return ExtractedBnpl(
        merchant=merchant,
        order_id=order_id,
        total_amount=total_amount,
        installment_amount=installments[0].amount,
        currency="AUD",  # default AUD for AU Afterpay, or detect from symbol
        start_date=installments[0].due_date,
        interval_count=interval_count,
        max_occurrences=len(installments),
        installments=installments,
        type="afterpay",
        warnings=warnings,
        split_payment=split_payment,
    )


def _parse_from_text(
    text: str, *, reference_date: date | None = None
) -> ExtractedBnpl | None:
    """Fallback parser for plain-text emails."""
    merchant_match = re.search(
        r"(?:Your order with|Retailer:)\s*([^\n\r]+?)(?:\s*is confirmed|\s*Afterpay|\n|$)",
        text,
        re.IGNORECASE,
    )
    if not merchant_match:
        return None
    merchant = merchant_match.group(1).strip()

    order_match = re.search(
        r"Afterpay order number:\s*([A-Za-z0-9]+)", text, re.IGNORECASE
    )
    order_id = order_match.group(1).strip() if order_match else "UNKNOWN"

    # Search for payments
    installments: list[InstallmentDetail] = []
    warnings: list[str] = []
    payment_blocks = re.findall(
        r"(FIRST|SECOND|THIRD|FOURTH|\d+(?:st|nd|rd|th))\s+PAYMENT[\s\S]*?\$?(\d+\.\d{2})[\s\S]*?DUE DATE:\s*([^\n\r]+)",
        text,
        re.IGNORECASE,
    )

    for idx, (_, amount_str, raw_date_str) in enumerate(payment_blocks, start=1):
        date_str = raw_date_str.strip()
        amt = _parse_amount(amount_str)
        dt = _parse_date(date_str)
        if dt is not None:
            dt, warn = reconcile_date_weekday(
                dt, date_str, reference_date=reference_date
            )
        else:
            dt, warn = _parse_bnpl_date_checked(date_str, reference_date=reference_date)
        if warn:
            warnings.append(warn)
        if amt and dt:
            installments.append(
                InstallmentDetail(index=idx, amount=amt, due_date=dt, status=None)
            )

    if not installments:
        return None

    total_match = re.search(r"Total\s*\$?(\d+\.\d{2})", text, re.IGNORECASE)
    total_amount = (
        Decimal(total_match.group(1))
        if total_match
        else sum((i.amount for i in installments), Decimal("0"))
    )

    explicit_pct = _extract_down_payment_percent(text)
    split_payment = detect_split_payment(
        [
            (inst.index, len(installments), inst.amount, inst.due_date)
            for inst in installments
        ],
        total_amount=total_amount,
        explicit_down_payment_percent=explicit_pct,
        explicit_purchase_day_cue=_has_purchase_day_cue(text),
    )

    interval_count = 2
    if (
        split_payment is not None
        and split_payment.subsequent_interval_count is not None
    ):
        interval_count = split_payment.subsequent_interval_count
    elif len(installments) >= 2:
        diff_days = (installments[1].due_date - installments[0].due_date).days
        if 6 <= diff_days <= 8:
            interval_count = 1
        elif 12 <= diff_days <= 16:
            interval_count = 2

    return ExtractedBnpl(
        merchant=merchant,
        order_id=order_id,
        total_amount=total_amount,
        installment_amount=installments[0].amount,
        currency="AUD",
        start_date=installments[0].due_date,
        interval_count=interval_count,
        max_occurrences=len(installments),
        installments=installments,
        type="afterpay",
        warnings=warnings,
        split_payment=split_payment,
    )


# ---------------------------------------------------------------------------
# Screenshot / BNPL instalment list parsing (Afterpay "Your orders" view)
# ---------------------------------------------------------------------------

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_WEEKDAY_NAMES: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "weds": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}

_WD_TOKEN = (
    r"\b("
    r"Mon(?:day)?|Tue(?:s(?:day)?)?|Wed(?:s|nesday)?|"
    r"Thu(?:r(?:s(?:day)?)?)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?"
    r")\b"
)
_WD_TOKEN_RE = re.compile(_WD_TOKEN, re.IGNORECASE)
_WD_DM_RE = re.compile(
    _WD_TOKEN + r"\.?,?\s+(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})(?:,?\s+\d{4})?\b",
    re.IGNORECASE,
)
_WD_MD_RE = re.compile(
    _WD_TOKEN + r"\.?,?\s+([A-Za-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+\d{4})?\b",
    re.IGNORECASE,
)
_WD_DMY_SLASH_RE = re.compile(
    _WD_TOKEN + r"\.?,?\s+(\d{1,2})/(\d{1,2})(?:/\d{4})?\b",
    re.IGNORECASE,
)
_WD_ISO_RE = re.compile(
    _WD_TOKEN + r"\.?,?\s+\d{4}-(\d{1,2})-(\d{1,2})\b",
    re.IGNORECASE,
)


def _find_weekday_mentions(
    source_text: str, month: int, day: int
) -> list[tuple[int, str]]:
    """Find (weekday_index, raw_label) pairs in source_text matching (month, day)."""
    matches: list[tuple[int, str]] = []
    for m in _WD_DM_RE.finditer(source_text):
        wd = _WEEKDAY_NAMES.get(m.group(1).lower())
        m_month = _MONTH_NAMES.get(m.group(3).lower())
        if wd is not None and m_month == month and int(m.group(2)) == day:
            matches.append((wd, m.group(1)))
    for m in _WD_MD_RE.finditer(source_text):
        wd = _WEEKDAY_NAMES.get(m.group(1).lower())
        m_month = _MONTH_NAMES.get(m.group(2).lower())
        if wd is not None and m_month == month and int(m.group(3)) == day:
            matches.append((wd, m.group(1)))
    for m in _WD_DMY_SLASH_RE.finditer(source_text):
        wd = _WEEKDAY_NAMES.get(m.group(1).lower())
        if wd is not None and int(m.group(3)) == month and int(m.group(2)) == day:
            matches.append((wd, m.group(1)))
    for m in _WD_ISO_RE.finditer(source_text):
        wd = _WEEKDAY_NAMES.get(m.group(1).lower())
        if wd is not None and int(m.group(2)) == month and int(m.group(3)) == day:
            matches.append((wd, m.group(1)))
    return matches


def reconcile_date_weekday(
    parsed: date | None,
    source_text: str | None,
    *,
    reference_date: date | None = None,
) -> tuple[date | None, str | None]:
    """Reconcile a parsed date against any weekday printed with it in source_text.

    When source_text includes a weekday for the same (month, day) — e.g.
    'Sun, 27 Dec' — and `parsed` falls on a different weekday, try `ref.year`
    then `ref.year + 1` and pick the year whose weekday matches. If neither
    matches, leave `parsed` unchanged and return a warning string (also logged).
    """
    if parsed is None or not source_text:
        return parsed, None

    mentions = _find_weekday_mentions(source_text, parsed.month, parsed.day)
    if not mentions:
        return parsed, None

    if any(wd == parsed.weekday() for wd, _ in mentions):
        return parsed, None

    expected_wd, wd_label = mentions[0]
    ref = reference_date or date.today()
    for year in (ref.year, ref.year + 1):
        try:
            candidate = date(year, parsed.month, parsed.day)
        except ValueError:
            continue
        if candidate.weekday() == expected_wd:
            logger.info(
                "Reconciled due_date year %s -> %s to match source weekday '%s'",
                parsed.isoformat(),
                candidate.isoformat(),
                wd_label,
            )
            return candidate, None

    warning = (
        f"Parsed date {parsed.isoformat()} ({parsed.strftime('%a')}) does not "
        f"match source weekday '{wd_label}' and could not be reconciled in "
        f"{ref.year}-{ref.year + 1}"
    )
    logger.warning("%s", warning)
    return parsed, warning


_WEEKDAY_PREFIX = r"(?:\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+)?"
_DMY_MONTH_YEAR_RE = re.compile(
    _WEEKDAY_PREFIX + r"\b(\d{1,2})\s+([A-Za-z]{3,9}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
_MDY_MONTH_YEAR_RE = re.compile(
    _WEEKDAY_PREFIX + r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
_DM_NO_YEAR_RE = re.compile(
    _WEEKDAY_PREFIX + r"\b(\d{1,2})\s+([A-Za-z]{3,9})\b",
    re.IGNORECASE,
)
_MD_NO_YEAR_RE = re.compile(
    _WEEKDAY_PREFIX + r"\b([A-Za-z]{3,9})\s+(\d{1,2})\b",
    re.IGNORECASE,
)

_COUNTER_RE = re.compile(r"\b(\d{1,2})\s*(?:of|/)\s*(\d{1,2})\b", re.IGNORECASE)
_ANCHOR_LINE_RE = re.compile(
    r"^\s*(\d{1,2})\s+of\s+(\d{1,2})\s*(?:[•·\-|•]|\s)\s*(.+?)\s*$",
    re.IGNORECASE,
)
_INLINE_AMOUNT_RE = re.compile(
    r"(?:\bPay\s+)?\$\s*(\d{1,3}(?:,\d{3})*\.\d{2})\b",
    re.IGNORECASE,
)
_STANDALONE_AMOUNT_RE = re.compile(
    r"^\s*(?:Pay\s+)?\$\s*(\d{1,3}(?:,\d{3})*\.\d{2})\s*$",
    re.IGNORECASE,
)
_CLOCK_RE = re.compile(r"^\d{1,2}:\d{2}(?:\s*[AP]M)?$", re.IGNORECASE)
_DUE_IN_DAYS_RE = re.compile(r"^due\s+in\s+\d+\s+days?$", re.IGNORECASE)
_NOISE_PHRASES: frozenset[str] = frozenset(
    {
        "your orders",
        "total you owe",
        "upcoming payments",
        "active orders",
        "history",
        "make multiple payments",
        "logo",
        "multiple orders",
    }
)


@dataclass(frozen=True)
class BnplInstallmentRow:
    """One instalment extracted from an Afterpay / BNPL list screenshot."""

    merchant: str
    amount: Decimal
    due_date: date
    installment_number: int
    total_installments: int
    currency: str = "AUD"
    warnings: tuple[str, ...] = ()
    split_payment: SplitPaymentInfo | None = None
    order_id: str | None = None

    @property
    def installment_label(self) -> str:
        return f"{self.installment_number} of {self.total_installments}"

    @property
    def remaining_installments(self) -> int:
        return max(0, self.total_installments - self.installment_number)

    def to_meta(self) -> dict[str, Any]:
        interval_count = (
            self.split_payment.subsequent_interval_count
            if self.split_payment is not None
            and self.split_payment.subsequent_interval_count is not None
            else 2
        )
        meta: dict[str, Any] = {
            "type": "afterpay",
            "source_kind": "bnpl_list",
            "merchant": self.merchant,
            "installment_number": self.installment_number,
            "total_installments": self.total_installments,
            "installment_label": self.installment_label,
            "remaining_installments": self.remaining_installments,
            "interval_count": interval_count,
            "max_occurrences": self.total_installments,
        }
        if self.order_id:
            meta["order_id"] = self.order_id
        warnings = list(self.warnings)
        if self.split_payment is not None:
            meta["split_payment"] = self.split_payment.to_dict()
            if self.split_payment.uncertain:
                reason = (
                    self.split_payment.uncertainty_reason
                    or "split-payment structure could not be fully verified"
                )
                uncertain_warning = (
                    f"Uncertain split-payment detection ({reason}); "
                    "please verify instalments before confirming."
                )
                if uncertain_warning not in warnings:
                    warnings.append(uncertain_warning)
        if warnings:
            meta["warnings"] = warnings
        return meta


# ---------------------------------------------------------------------------
# Split-payment detection (purchase-day % down + different subsequent cadence)
# ---------------------------------------------------------------------------

_DOWN_PAYMENT_PCT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(\d{1,2}(?:\.\d{1,2})?)\s*%\s*"
        r"(?:up\s*front|upfront|down(?:\s+payment)?|due\s+today|paid\s+today|today|deposit)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:first\s+payment|down\s+payment|up\s*front|upfront|pay\s+today)"
        r"[^.\n\r]{0,30}?\b(\d{1,2}(?:\.\d{1,2})?)\s*%",
        re.IGNORECASE,
    ),
)
_PURCHASE_DAY_CUE_RE = re.compile(
    r"\b(?:due\s+today|paid\s+today|pay\s+today|up\s*front|upfront|down\s+payment|purchase\s+day)\b",
    re.IGNORECASE,
)


def _parse_percent_value(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            pct = Decimal(str(value))
        except InvalidOperation:
            return None
    elif isinstance(value, str):
        clean = value.strip().rstrip("%").strip()
        if not clean:
            return None
        try:
            pct = Decimal(clean)
        except InvalidOperation:
            return None
    else:
        return None
    if pct <= 0 or pct >= 100:
        return None
    return pct.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _extract_down_payment_percent(text: str | None) -> Decimal | None:
    if not text:
        return None
    for pattern in _DOWN_PAYMENT_PCT_PATTERNS:
        match = pattern.search(text)
        if match:
            pct = _parse_percent_value(match.group(1))
            if pct is not None:
                return pct
    return None


def _has_purchase_day_cue(text: str | None) -> bool:
    return bool(text and _PURCHASE_DAY_CUE_RE.search(text))


def detect_split_payment(
    installments: list[tuple[int, int, Decimal, date]],
    *,
    total_amount: Decimal | None = None,
    explicit_down_payment_percent: Decimal | None = None,
    explicit_purchase_day_cue: bool = False,
) -> SplitPaymentInfo | None:
    """Detect an Afterpay split-payment schedule from an order's instalments.

    Each tuple in `installments` is (installment_number, total_installments, amount, due_date).
    Returns a `SplitPaymentInfo` (with role="down_payment") when the first payment
    is an upfront purchase-day down payment followed by subsequent payments on a
    different cadence (e.g. Tuesday purchase -> subsequent Sundays) or with a
    materially different down-payment percentage. Returns None for standard flat
    equal-cadence schedules so existing behaviour stays untouched.
    """
    if len(installments) < 2:
        return None

    ordered = sorted(installments, key=lambda item: (item[0], item[3]))
    first_num, total_inst, first_amt, first_date = ordered[0]
    if first_num != 1:
        return None

    subsequent = ordered[1:]
    # Require strictly increasing instalment numbers and dates after payment 1.
    prev_num = first_num
    prev_date = first_date
    for num, _, _, due in subsequent:
        if num <= prev_num or due <= prev_date:
            return None
        prev_num = num
        prev_date = due

    subsequent_dates = tuple(item[3] for item in subsequent)
    subsequent_amounts = [item[2] for item in subsequent]
    first_gap = (subsequent_dates[0] - first_date).days
    subsequent_gaps = [
        (subsequent_dates[i] - subsequent_dates[i - 1]).days
        for i in range(1, len(subsequent_dates))
    ]
    subsequent_weekdays = [d.weekday() for d in subsequent_dates]
    subsequent_weekday_name = (
        subsequent_dates[0].strftime("%A")
        if len(set(subsequent_weekdays)) == 1
        else None
    )
    weekday_shifted = first_date.weekday() != subsequent_dates[0].weekday()

    subsequent_cadence: str
    subsequent_interval_count: int | None
    expected_gap: int | None
    if subsequent_gaps:
        if all(6 <= g <= 8 for g in subsequent_gaps) and subsequent_weekday_name:
            subsequent_cadence = "weekly"
            subsequent_interval_count = 1
            expected_gap = 7
        elif all(12 <= g <= 16 for g in subsequent_gaps) and subsequent_weekday_name:
            subsequent_cadence = "fortnightly"
            subsequent_interval_count = 2
            expected_gap = 14
        elif all(27 <= g <= 32 for g in subsequent_gaps):
            subsequent_cadence = "monthly"
            subsequent_interval_count = None
            expected_gap = 30
        else:
            subsequent_cadence = "irregular"
            subsequent_interval_count = None
            expected_gap = None
    elif total_inst == 2:
        subsequent_cadence = "single"
        subsequent_interval_count = None
        expected_gap = None
    else:
        subsequent_cadence = "unknown"
        subsequent_interval_count = None
        expected_gap = None

    if subsequent_cadence in ("weekly", "fortnightly", "monthly"):
        cadence_shifted = weekday_shifted or (
            expected_gap is not None and abs(first_gap - expected_gap) > 2
        )
    elif subsequent_cadence == "irregular":
        cadence_shifted = weekday_shifted and first_gap not in (7, 14)
    else:
        cadence_shifted = (
            weekday_shifted and 1 <= first_gap <= 20 and first_gap not in (7, 14)
        )

    subsequent_uniform = all(
        abs(amt - subsequent_amounts[0]) <= Decimal("0.05")
        for amt in subsequent_amounts
    )
    typical_subsequent = (
        subsequent_amounts[0].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if subsequent_uniform
        else None
    )
    subsequent_avg = sum(subsequent_amounts, Decimal("0")) / Decimal(
        len(subsequent_amounts)
    )
    amount_differs = abs(first_amt - subsequent_avg) > max(
        Decimal("0.50"), subsequent_avg * Decimal("0.02")
    )

    visible_sum = sum((item[2] for item in ordered), Decimal("0"))
    order_total: Decimal | None
    if total_amount is not None and total_amount >= visible_sum:
        order_total = total_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    elif len(ordered) == total_inst:
        order_total = visible_sum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    elif typical_subsequent is not None and total_inst >= len(ordered):
        order_total = (first_amt + typical_subsequent * (total_inst - 1)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    else:
        order_total = None

    remainder_amount = (
        (order_total - first_amt).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if order_total is not None
        else None
    )
    computed_pct = (
        ((first_amt / order_total) * Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if order_total is not None and order_total > 0
        else None
    )
    down_payment_pct = (
        explicit_down_payment_percent
        if explicit_down_payment_percent is not None
        else computed_pct
    )

    explicit_non_equal = (
        explicit_down_payment_percent is not None
        and total_inst > 0
        and abs(explicit_down_payment_percent - (Decimal("100") / Decimal(total_inst)))
        > Decimal("2")
    )
    if not cadence_shifted and not amount_differs and not explicit_non_equal:
        return None

    uncertain = False
    uncertainty_reason: str | None = None
    if (
        explicit_down_payment_percent is not None
        and computed_pct is not None
        and abs(explicit_down_payment_percent - computed_pct) > Decimal("2")
    ):
        uncertain = True
        uncertainty_reason = (
            f"stated down payment ({explicit_down_payment_percent}%) "
            f"differs from calculated ({computed_pct}%)"
        )
    elif subsequent_cadence == "irregular":
        uncertain = True
        uncertainty_reason = (
            "subsequent instalment dates do not follow a uniform weekly or "
            "fortnightly cadence"
        )
    elif subsequent_cadence == "unknown":
        uncertain = True
        uncertainty_reason = (
            "only one subsequent instalment visible; subsequent cadence could "
            "not be confirmed"
        )
    elif not cadence_shifted:
        uncertain = True
        uncertainty_reason = (
            "first payment differs in amount from subsequent instalments "
            "without a cadence shift"
        )
    elif down_payment_pct is None:
        uncertain = True
        uncertainty_reason = "down payment percentage could not be determined"

    return SplitPaymentInfo(
        role="down_payment",
        installment_label=f"{first_num} of {total_inst}",
        first_payment_amount=first_amt.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ),
        first_payment_percentage=down_payment_pct,
        first_payment_date=first_date,
        first_payment_cadence="purchase_day",
        subsequent_cadence=subsequent_cadence,
        subsequent_interval_count=subsequent_interval_count,
        subsequent_weekday=subsequent_weekday_name,
        subsequent_dates=subsequent_dates,
        subsequent_count=max(len(subsequent), total_inst - 1),
        subsequent_amount=typical_subsequent,
        remainder_amount=remainder_amount,
        order_total=order_total,
        uncertain=uncertain,
        uncertainty_reason=uncertainty_reason,
        confirmed_by_user=False,
    )


def annotate_split_payments(
    rows: list[BnplInstallmentRow],
    *,
    explicit_percents: dict[int, Decimal] | None = None,
    purchase_day_cues: set[int] | None = None,
    order_total: Decimal | None = None,
) -> list[BnplInstallmentRow]:
    """Group per-instalment rows by merchant order and attach SplitPaymentInfo when detected."""
    if len(rows) < 2:
        return rows

    # Cluster row indices by matching merchant and same total_installments.
    clusters: list[list[int]] = []
    for idx, row in enumerate(rows):
        placed = False
        for cluster in clusters:
            anchor = rows[cluster[0]]
            if anchor.total_installments == row.total_installments and merchants_match(
                anchor.merchant, row.merchant
            ):
                cluster.append(idx)
                placed = True
                break
        if not placed:
            clusters.append([idx])

    annotated = list(rows)
    for cluster in clusters:
        if len(cluster) < 2:
            continue
        by_num: dict[int, list[int]] = {}
        for idx in cluster:
            by_num.setdefault(rows[idx].installment_number, []).append(idx)
        # Only attempt split detection when instalment #1 is present and each
        # instalment number in the cluster maps cleanly to one row (avoid mixing
        # two simultaneous orders from the same merchant).
        if 1 not in by_num or any(len(indices) > 1 for indices in by_num.values()):
            continue

        ordered_indices = [by_num[num][0] for num in sorted(by_num)]
        first_idx = ordered_indices[0]
        explicit_pct = (
            explicit_percents.get(first_idx) if explicit_percents is not None else None
        )
        has_cue = purchase_day_cues is not None and first_idx in purchase_day_cues
        # Only pass document-level order_total when all rows belong to this cluster.
        cluster_total = order_total if len(clusters) == 1 else None

        split_info = detect_split_payment(
            [
                (
                    rows[i].installment_number,
                    rows[i].total_installments,
                    rows[i].amount,
                    rows[i].due_date,
                )
                for i in ordered_indices
            ],
            total_amount=cluster_total,
            explicit_down_payment_percent=explicit_pct,
            explicit_purchase_day_cue=has_cue,
        )
        if split_info is None:
            continue

        for i in ordered_indices:
            row = rows[i]
            row_split = replace(
                split_info,
                role="down_payment" if row.installment_number == 1 else "subsequent",
                installment_label=row.installment_label,
            )
            annotated[i] = replace(row, split_payment=row_split)

    return annotated


def _clean_merchant(value: str) -> str:
    text = re.sub(r"\s+", " ", value).strip()
    text = re.sub(r"^afterpay\s*:\s*", "", text, flags=re.IGNORECASE).strip()
    return text


def _is_noise_merchant(value: str) -> bool:
    low = value.strip().lower()
    if not low or low in _NOISE_PHRASES:
        return True
    if _DUE_IN_DAYS_RE.match(low) or _CLOCK_RE.match(low):
        return True
    return False


def _parse_bnpl_amount(value: Any) -> Decimal | None:
    """Parse an AUD instalment amount from numeric or string form (e.g. 'Pay $28.50')."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            dec = Decimal(str(value))
        except InvalidOperation:
            return None
    elif isinstance(value, str):
        match = _INLINE_AMOUNT_RE.search(value)
        raw = match.group(1) if match else re.sub(r"[^\d.,]", "", value)
        raw = raw.replace(",", "")
        if not raw:
            return None
        try:
            dec = Decimal(raw)
        except InvalidOperation:
            return None
    else:
        return None

    if dec <= 0:
        return None
    return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _parse_installment_counter(
    label: Any = None,
    number: Any = None,
    total: Any = None,
    fallback_text: str | None = None,
) -> tuple[int, int] | None:
    """Extract and validate an (n, m) instalment counter where 1 <= n <= m, m >= 2."""
    if (
        number is not None
        and total is not None
        and not isinstance(number, bool)
        and not isinstance(total, bool)
    ):
        try:
            n = int(number)
            m = int(total)
            if 1 <= n <= m and m >= 2:
                return (n, m)
        except (ValueError, TypeError):
            pass

    for candidate in (label, fallback_text):
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        match = _COUNTER_RE.search(candidate)
        if match:
            n, m = int(match.group(1)), int(match.group(2))
            if 1 <= n <= m and m >= 2:
                return (n, m)
    return None


def _extract_explicit_year_month(text: str) -> tuple[int, int] | None:
    """Return (year, month) when `text` contains an explicit 4-digit year."""
    iso = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text)
    if iso:
        y, m = int(iso.group(1)), int(iso.group(2))
        if 1 <= m <= 12:
            return (y, m)
    dmy = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", text)
    if dmy:
        m, y = int(dmy.group(2)), int(dmy.group(3))
        if 1 <= m <= 12:
            return (y, m)
    for regex, month_group, year_group in (
        (_DMY_MONTH_YEAR_RE, 2, 3),
        (_MDY_MONTH_YEAR_RE, 1, 3),
    ):
        match = regex.search(text)
        if match:
            month = _MONTH_NAMES.get(match.group(month_group).lower())
            if month is not None:
                return (int(match.group(year_group)), month)
    return None


def _resolve_yearless_date(
    month: int,
    day: int,
    *,
    reference_date: date | None = None,
    explicit_year_hint: tuple[int, int] | None = None,
) -> date | None:
    if explicit_year_hint is not None:
        hint_year, hint_month = explicit_year_hint
        if hint_month <= 3 and month >= 10:
            year = hint_year - 1
        elif hint_month >= 10 and month <= 3:
            year = hint_year + 1
        else:
            year = hint_year
        try:
            return date(year, month, day)
        except ValueError:
            return None

    ref = reference_date or date.today()
    candidate: date | None = None
    for y in (ref.year, ref.year + 1, ref.year - 1):
        try:
            candidate = date(y, month, day)
            break
        except ValueError:
            continue
    if candidate is None:
        return None

    if candidate < ref - timedelta(days=60):
        try:
            return date(candidate.year + 1, month, day)
        except ValueError:
            return candidate
    if candidate > ref + timedelta(days=300):
        try:
            return date(candidate.year - 1, month, day)
        except ValueError:
            return candidate
    return candidate


def _parse_bnpl_date_checked(
    text: str,
    *,
    reference_date: date | None = None,
    explicit_year_hint: tuple[int, int] | None = None,
) -> tuple[date | None, str | None]:
    """Parse an Afterpay date string and reconcile any weekday mismatch."""
    if not text or not text.strip():
        return None, None

    # Strip any leading "n of m •" counter prefix if embedded.
    cleaned = re.sub(
        r"^\s*\d{1,2}\s*(?:of|/)\s*\d{1,2}\s*[•·\-|]?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()

    parsed: date | None = None

    # 1. Explicit numeric dates (YYYY-MM-DD, DD/MM/YYYY)
    numeric = _parse_date(cleaned)
    if numeric is not None:
        parsed = numeric

    # 2. Explicit month-name dates with year ('3 Jan, 2027', 'Jan 3, 2027')
    if parsed is None:
        m_dmy = _DMY_MONTH_YEAR_RE.search(cleaned)
        if m_dmy:
            day = int(m_dmy.group(1))
            month = _MONTH_NAMES.get(m_dmy.group(2).lower())
            year = int(m_dmy.group(3))
            if month is not None:
                try:
                    parsed = date(year, month, day)
                except ValueError:
                    return None, None

    if parsed is None:
        m_mdy = _MDY_MONTH_YEAR_RE.search(cleaned)
        if m_mdy:
            month = _MONTH_NAMES.get(m_mdy.group(1).lower())
            day = int(m_mdy.group(2))
            year = int(m_mdy.group(3))
            if month is not None:
                try:
                    parsed = date(year, month, day)
                except ValueError:
                    return None, None

    # 3. Yearless month-name dates ('Sun, 27 Dec', '27 Dec', 'Sun, Dec 27')
    if parsed is None:
        m_dm = _DM_NO_YEAR_RE.search(cleaned)
        if m_dm:
            day = int(m_dm.group(1))
            month = _MONTH_NAMES.get(m_dm.group(2).lower())
            if month is not None:
                parsed = _resolve_yearless_date(
                    month,
                    day,
                    reference_date=reference_date,
                    explicit_year_hint=explicit_year_hint,
                )

    if parsed is None:
        m_md = _MD_NO_YEAR_RE.search(cleaned)
        if m_md:
            month = _MONTH_NAMES.get(m_md.group(1).lower())
            day = int(m_md.group(2))
            if month is not None:
                parsed = _resolve_yearless_date(
                    month,
                    day,
                    reference_date=reference_date,
                    explicit_year_hint=explicit_year_hint,
                )

    if parsed is None:
        return None, None
    return reconcile_date_weekday(parsed, cleaned, reference_date=reference_date)


def parse_bnpl_date(
    text: str,
    *,
    reference_date: date | None = None,
    explicit_year_hint: tuple[int, int] | None = None,
) -> date | None:
    """Parse Afterpay screenshot date strings such as 'Sun, 27 Dec' or '3 Jan, 2027'."""
    parsed, _ = _parse_bnpl_date_checked(
        text,
        reference_date=reference_date,
        explicit_year_hint=explicit_year_hint,
    )
    return parsed


def parse_afterpay_installments_payload(
    payload: dict[str, Any],
    *,
    reference_date: date | None = None,
    raw_text: str | None = None,
) -> list[BnplInstallmentRow]:
    """Validate and normalize a vision-LLM JSON payload containing BNPL instalments.

    Returns an empty list when the payload does not represent a BNPL instalment
    list (e.g. an ordinary single bill or rows without an 'n of m' counter).
    """
    raw_items = payload.get("installments")
    if not isinstance(raw_items, list) or not raw_items:
        return []

    explicit_hint: tuple[int, int] | None = None
    for item in raw_items:
        if isinstance(item, dict):
            raw_hint = str(item.get("due_date") or "")
            if _WD_TOKEN_RE.search(raw_hint):
                continue
            hint = _extract_explicit_year_month(raw_hint)
            if hint is not None:
                explicit_hint = hint
                break

    rows: list[BnplInstallmentRow] = []
    explicit_percents: dict[int, Decimal] = {}
    purchase_day_cues: set[int] = set()
    doc_percent = _parse_percent_value(payload.get("down_payment_percent"))
    if doc_percent is None and raw_text:
        doc_percent = _extract_down_payment_percent(raw_text)
    doc_total = _parse_bnpl_amount(payload.get("total_amount"))

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        merchant = _clean_merchant(str(item.get("merchant") or ""))
        if _is_noise_merchant(merchant):
            continue
        amount = _parse_bnpl_amount(item.get("amount"))
        if amount is None:
            continue
        raw_due = str(item.get("due_date") or "")
        counter = _parse_installment_counter(
            label=item.get("installment_label") or item.get("counter"),
            number=item.get("installment_number"),
            total=item.get("total_installments"),
            fallback_text=raw_due,
        )
        if counter is None:
            continue
        due, warning = _parse_bnpl_date_checked(
            raw_due,
            reference_date=reference_date,
            explicit_year_hint=explicit_hint,
        )
        if due is None:
            continue
        if (
            warning is None
            and raw_text
            and not _find_weekday_mentions(raw_due, due.month, due.day)
        ):
            due, warning = reconcile_date_weekday(
                due, raw_text, reference_date=reference_date
            )
            if due is None:
                continue

        row_idx = len(rows)
        note_parts = " ".join(
            str(part)
            for part in (
                raw_due,
                item.get("installment_label"),
                item.get("payment_note"),
                item.get("status"),
            )
            if part
        )
        item_pct = _parse_percent_value(
            item.get("down_payment_percent")
        ) or _extract_down_payment_percent(note_parts)
        if item_pct is not None:
            explicit_percents[row_idx] = item_pct
        elif counter[0] == 1 and doc_percent is not None:
            explicit_percents[row_idx] = doc_percent
        if _has_purchase_day_cue(note_parts):
            purchase_day_cues.add(row_idx)

        rows.append(
            BnplInstallmentRow(
                merchant=merchant,
                amount=amount,
                due_date=due,
                installment_number=counter[0],
                total_installments=counter[1],
                currency="AUD",
                warnings=(warning,) if warning else (),
            )
        )
    return annotate_split_payments(
        rows,
        explicit_percents=explicit_percents,
        purchase_day_cues=purchase_day_cues,
        order_total=doc_total,
    )


def _is_avatar_or_noise_line(line: str, next_line: str | None = None) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    low = stripped.lower()
    if low in _NOISE_PHRASES or _DUE_IN_DAYS_RE.match(low) or _CLOCK_RE.match(low):
        return True
    # Single-letter avatar initials (M, A, U, C) or numeric battery badge.
    if len(stripped) == 1 or stripped.isdigit():
        return True
    # Brand logo text duplicated right above the actual merchant name (e.g.
    # "ebay" above "eBay", "BING LEE" above "Bing Lee Electrics ...").
    if next_line is not None:
        next_clean = _INLINE_AMOUNT_RE.sub("", next_line).strip().lower()
        if next_clean and next_clean != low and next_clean.startswith(low):
            return True
        if next_clean == low and stripped.islower():
            return True
    return False


def parse_afterpay_orders_text(
    text: str, *, reference_date: date | None = None
) -> list[BnplInstallmentRow]:
    """Parse OCR text of an Afterpay 'Your orders' instalment list screenshot."""
    raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not raw_lines:
        return []

    # Locate every "n of m • <date>" anchor line first.
    anchors: list[tuple[int, int, int, str]] = []
    explicit_hint: tuple[int, int] | None = None
    for idx, line in enumerate(raw_lines):
        match = _ANCHOR_LINE_RE.match(line)
        if not match:
            continue
        n, m = int(match.group(1)), int(match.group(2))
        if not (1 <= n <= m and m >= 2):
            continue
        date_part = match.group(3).strip()
        hint = _extract_explicit_year_month(date_part)
        if hint is not None and explicit_hint is None:
            explicit_hint = hint
        anchors.append((idx, n, m, date_part))

    if not anchors:
        return []

    # Identify standalone amount lines that belong to the summary header
    # ("$1,341.03" right before "Total you owe", "$643.20" before "Due in 15 days").
    summary_indices: set[int] = set()
    for idx, line in enumerate(raw_lines):
        if _STANDALONE_AMOUNT_RE.match(line) and idx + 1 < len(raw_lines):
            nxt = raw_lines[idx + 1].lower()
            if nxt == "total you owe" or _DUE_IN_DAYS_RE.match(nxt):
                summary_indices.add(idx)

    rows: list[BnplInstallmentRow] = []
    explicit_percents: dict[int, Decimal] = {}
    purchase_day_cues: set[int] = set()
    consumed_after: set[int] = set()
    for pos, (anchor_idx, n, m, date_part) in enumerate(anchors):
        due, warning = _parse_bnpl_date_checked(
            date_part,
            reference_date=reference_date,
            explicit_year_hint=explicit_hint,
        )
        if due is None:
            continue

        prev_anchor_idx = anchors[pos - 1][0] if pos > 0 else -1
        next_anchor_idx = (
            anchors[pos + 1][0] if pos + 1 < len(anchors) else len(raw_lines)
        )

        # Collect candidate lines between the previous anchor and this anchor.
        merchant: str | None = None
        amount: Decimal | None = None
        window_start = prev_anchor_idx + 1
        candidate_lines: list[tuple[int, str]] = [
            (i, raw_lines[i])
            for i in range(window_start, anchor_idx)
            if i not in consumed_after and i not in summary_indices
        ]

        # Walk backwards from the anchor to find the merchant line (and inline/adjacent amount).
        for offset in range(len(candidate_lines) - 1, -1, -1):
            line_idx, line = candidate_lines[offset]
            if _STANDALONE_AMOUNT_RE.match(line):
                if amount is None:
                    amount = _parse_bnpl_amount(line)
                continue
            next_candidate = (
                candidate_lines[offset + 1][1]
                if offset + 1 < len(candidate_lines)
                else None
            )
            if _is_avatar_or_noise_line(line, next_candidate):
                continue
            inline = _INLINE_AMOUNT_RE.search(line)
            if inline:
                if amount is None:
                    amount = _parse_bnpl_amount(inline.group(1))
                cleaned_m = _clean_merchant(_INLINE_AMOUNT_RE.sub("", line).strip())
            else:
                cleaned_m = _clean_merchant(line)
            if cleaned_m and not _is_noise_merchant(cleaned_m):
                merchant = cleaned_m
                break

        # If amount sits on the line immediately after the anchor (e.g. "Pay $28.50" button).
        if amount is None and anchor_idx + 1 < next_anchor_idx:
            after_idx = anchor_idx + 1
            if after_idx not in summary_indices and _STANDALONE_AMOUNT_RE.match(
                raw_lines[after_idx]
            ):
                amount = _parse_bnpl_amount(raw_lines[after_idx])
                consumed_after.add(after_idx)

        # Single-order detail screens list the merchant once above '1 of m',
        # followed by consecutive '2 of m', '3 of m', ... anchors with amounts.
        if (
            merchant is None
            and amount is not None
            and rows
            and rows[-1].total_installments == m
            and rows[-1].installment_number == n - 1
        ):
            merchant = rows[-1].merchant

        if merchant is None or amount is None:
            # Clipped/incomplete row at top or bottom edge — skip.
            continue

        row_idx = len(rows)
        context_text = " ".join(
            [raw_lines[anchor_idx]] + [line for _, line in candidate_lines]
        )
        pct = _extract_down_payment_percent(context_text)
        if pct is not None:
            explicit_percents[row_idx] = pct
        if _has_purchase_day_cue(context_text):
            purchase_day_cues.add(row_idx)

        rows.append(
            BnplInstallmentRow(
                merchant=merchant,
                amount=amount,
                due_date=due,
                installment_number=n,
                total_installments=m,
                currency="AUD",
                warnings=(warning,) if warning else (),
            )
        )

    return annotate_split_payments(
        rows,
        explicit_percents=explicit_percents,
        purchase_day_cues=purchase_day_cues,
    )


def _normalize_merchant_for_compare(value: str) -> tuple[str, bool]:
    """Return (normalized_text, was_truncated_with_ellipsis)."""
    stripped = _clean_merchant(value)
    truncated = stripped.endswith("...") or stripped.endswith("…")
    stripped = stripped.rstrip(".… ").lower()
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped, truncated


def merchants_match(a: str, b: str) -> bool:
    """Compare two Afterpay merchant names, tolerating ellipsis truncation.

    Handles width changes between 'Pay $XX.XX' and '$XX.XX' rows (e.g.
    'Bing Lee Electri...' vs 'Bing Lee Electrics ...' vs 'Bing Lee Electrics Pty Limited')
    without merging distinct stores such as 'AMCALPHARMA...' vs 'AMCAL MARAL...'.
    """
    norm_a, trunc_a = _normalize_merchant_for_compare(a)
    norm_b, trunc_b = _normalize_merchant_for_compare(b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    if trunc_a and len(norm_a) >= 4 and norm_b.startswith(norm_a):
        return True
    if trunc_b and len(norm_b) >= 4 and norm_a.startswith(norm_b):
        return True
    return False
