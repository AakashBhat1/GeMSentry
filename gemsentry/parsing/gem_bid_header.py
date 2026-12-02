"""Read the identity fields from the first pages of a GeM bid document.

Used by manual PDF import: with no listing card to describe a bid, the record
is built from what the document itself states. The deeper signals (value,
EMD, turnover, buyer) are still read later by ``analyze_rfp_pdf``.

pypdf extracts GeM's bilingual header as ``<Hindi label> /<English label>
<value> <next Hindi label>``, so a value runs from its English label up to
the next non-ASCII word.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass

BID_NUMBER_RX = re.compile(r"\bGEM/\d{4}/[A-Z]/\d+\b")
_LABELLED_BID_NUMBER_RX = re.compile(r"Bid\s+Number\s*:?\s*(GEM/\d{4}/[A-Z]/\d+)\b", re.IGNORECASE)
_DATED_RX = re.compile(r"Dated\s*:?\s*(\d{2}-\d{2}-\d{4})")
_END_DATE_RX = re.compile(
    r"Bid\s+End\s+Date/Time\s+(\d{2}-\d{2}-\d{4})\s+(\d{2}:\d{2}(?::\d{2})?)",
    re.IGNORECASE,
)
_QUANTITY_RX = re.compile(r"/Total\s+Quantity\s+([\d,]+)", re.IGNORECASE)

# A field value stops at the next non-ASCII word (the following Hindi label),
# at GeM's GeMARPTS block, at the next "/Label", or at the bid-number line.
_VALUE_TAIL = (
    r"\s+([^\n]{1,4000}?)"
    r"(?=\s+[^\x00-\x7F]|\s+GeMARPTS\b|\s+/[A-Z]|\s+Bid\s+Number\b|\s+Dated\b|\s*$)"
)
MAX_FIELD_CHARS = 300
# pypdf leaves stray control bytes (e.g. \x01) in front of some Hindi labels.
_CONTROL_CHARS_RX = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")
_FIELD_RX = {
    "ministry": re.compile(r"/Ministry/State\s+Name" + _VALUE_TAIL, re.IGNORECASE),
    "department": re.compile(r"/Department\s+Name" + _VALUE_TAIL, re.IGNORECASE),
    "organisation": re.compile(r"/Organi[sz]ation\s+Name" + _VALUE_TAIL, re.IGNORECASE),
    "item_category": re.compile(r"/Item\s+Category" + _VALUE_TAIL, re.IGNORECASE),
}
_PLACEHOLDER_VALUES = {"N/A", "NA", "NIL", "-", "--"}


@dataclass(frozen=True)
class GemBidHeader:
    bid_no: str
    dated: str | None = None
    end_date: str | None = None
    item_category: str | None = None
    ministry: str | None = None
    department: str | None = None
    organisation: str | None = None
    total_quantity: int | None = None

    @property
    def department_line(self) -> str | None:
        """``Ministry | Department | Organisation``, the listing-card format."""
        parts = [p for p in (self.ministry, self.department, self.organisation) if p]
        return " | ".join(parts) if parts else None


def _clean_value(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = " ".join(raw.split()).strip(" :/")[:MAX_FIELD_CHARS].rstrip(" ,")
    if not value or set(value) <= {"*"} or value.upper() in _PLACEHOLDER_VALUES:
        return None
    return value


def _valid_date(day_month_year: str) -> bool:
    try:
        datetime.datetime.strptime(day_month_year, "%d-%m-%Y")
    except ValueError:
        return False
    return True


def _parse_end_date(text: str) -> str | None:
    match = _END_DATE_RX.search(text)
    if not match or not _valid_date(match.group(1)):
        return None
    clock = match.group(2)
    if clock.count(":") == 1:
        clock += ":00"
    return f"{match.group(1)} {clock}"


def _parse_quantity(text: str) -> int | None:
    match = _QUANTITY_RX.search(text)
    if not match:
        return None
    digits = match.group(1).replace(",", "")
    return int(digits) if digits.isdigit() else None


def parse_gem_bid_header(text: str | None) -> GemBidHeader | None:
    """Return the bid's identity fields, or ``None`` when ``text`` is not a GeM bid document."""
    if not text:
        return None
    text = _CONTROL_CHARS_RX.sub("", text)

    labelled = _LABELLED_BID_NUMBER_RX.search(text)
    bid_match = labelled.group(1) if labelled else None
    if bid_match is None:
        loose = BID_NUMBER_RX.search(text)
        bid_match = loose.group(0) if loose else None
    if bid_match is None:
        return None

    dated_match = _DATED_RX.search(text)
    dated = dated_match.group(1) if dated_match and _valid_date(dated_match.group(1)) else None

    fields = {
        name: _clean_value(m.group(1)) if (m := rx.search(text)) else None
        for name, rx in _FIELD_RX.items()
    }

    return GemBidHeader(
        bid_no=bid_match.upper(),
        dated=dated,
        end_date=_parse_end_date(text),
        total_quantity=_parse_quantity(text),
        **fields,
    )
