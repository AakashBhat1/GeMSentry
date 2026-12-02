"""Adapter for the BHEL tender portal (tenders.bhel.com).

``bhel.com/tenders`` only shows a three-row teaser; the real listing lives on
``tenders.bhel.com/tenders`` as a Drupal view table:

    NIT Number | Tender Description | Unit | Tender Opening Date

The description cell is not plain text -- it packs four labelled fields into
one string, with the clean subject line repeated as the anchor text::

    Tender NIT Number : NIT_180563
    Tender Notification Number : SHAPV00037 [GEM/2026/B/7865734]
    Tender Description : Supply of Semi-Automatic Dry Robotic Cleaning System...
    Date of Notification : 03-08-2026 07:00:00 PM

So the title comes from the anchor and the rest is unpacked into ``raw_data``.
The bracketed GeM reference, when present, means the same tender is also on
GeM -- kept for future cross-portal de-duplication.

One portal quirk: the host serves a self-signed certificate chain, so the
source config opts this one portal out of TLS verification.
"""

import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from gemsentry.constants import logger
from gemsentry.parsing.amounts import parse_amount_with_unit
from gemsentry.sources.http import fetch_html
from gemsentry.sources.table_adapter import HtmlTableAdapter

NIT_NUMBER, DESCRIPTION, UNIT, OPENING_DATE = range(4)

# "Label : value" pairs inside the description cell, non-greedy up to the next
# known label so a value containing a colon does not truncate the match.
_FIELD_RX = re.compile(
    r"(Tender NIT Number|Tender Notification Number|Tender Description|Date of Notification)"
    r"\s*:\s*(.*?)(?=\s*(?:Tender NIT Number|Tender Notification Number|"
    r"Tender Description|Date of Notification)\s*:|$)",
    re.IGNORECASE | re.DOTALL,
)

_GEM_REF_RX = re.compile(r"\[?(GEM/\d{4}/[A-Z]/\d+)\]?", re.IGNORECASE)


def parse_description_cell(text: str) -> dict[str, str]:
    """Unpack the packed 'Label : value' description cell into a dict."""
    fields = {}
    for label, value in _FIELD_RX.findall(text or ""):
        fields[label.strip().lower()] = " ".join(value.split())
    return fields


class BHELAdapter(HtmlTableAdapter):
    """Live tenders across BHEL units (Trichy, Ranipet, SBD, ISG Bangalore...)."""

    listing_path = "https://tenders.bhel.com/tenders"
    table_class = "views-table"
    min_cells = 4

    def row_to_tender(self, cells, row) -> dict[str, Any] | None:
        nit_number = self.cell_text(cells, NIT_NUMBER)
        raw_description = self.cell_text(cells, DESCRIPTION)
        if not nit_number or not raw_description:
            return None

        fields = parse_description_cell(raw_description)

        # The anchor text is the clean subject; the packed cell is the fallback.
        link = cells[DESCRIPTION].find("a") if DESCRIPTION < len(cells) else None
        title = (link.get_text(" ", strip=True) if link else "") \
            or fields.get("tender description") \
            or raw_description
        if not title:
            return None

        notification_number = fields.get("tender notification number", "")
        gem_ref = _GEM_REF_RX.search(notification_number)
        unit = self.cell_text(cells, UNIT)

        return self.normalize_tender(
            tender_id=f"BHEL_{nit_number}",
            title=title,
            buyer_org=unit or "BHEL",
            # The listing's "Tender Opening Date" runs ~10 days after the
            # notification date, i.e. it is when bids are opened rather than
            # when the tender was published -- so it is the operative deadline.
            closing_date=self.cell_text(cells, OPENING_DATE),
            published_date=fields.get("date of notification", ""),
            url=self.cell_link(cells, DESCRIPTION) or self.listing_url(),
            raw_data={
                "nit_number": nit_number,
                "unit": unit,
                "notification_number": notification_number,
                "gem_reference": gem_ref.group(1) if gem_ref else "",
            },
        )

    def row_haystack(self, tender: dict[str, Any]) -> str:
        raw = tender.get("raw_data") or {}
        return " ".join([
            tender.get("title", ""),
            tender.get("buyer_org", ""),
            raw.get("notification_number", ""),
        ])

    def fetch_active_tenders(self, keywords: list[str], max_pages: int = 5) -> list[dict[str, Any]]:
        """Paginate BHEL's Drupal view (`?page=0..N`) and enrich matched rows from detail pages."""
        keywords_lower = [k.lower().strip() for k in (keywords or []) if k and k.strip()]
        bounded_pages = max(1, min(int(max_pages or 5), 5))
        merged: dict[str, dict[str, Any]] = {}
        base = self.listing_url()

        for page_idx in range(bounded_pages):
            page_url = base if page_idx == 0 else f"{base}{'&' if '?' in base else '?'}page={page_idx}"
            logger.info("[%s] fetching %s", self.source_id, page_url)
            html = fetch_html(page_url, label=self.source_id, verify_tls=self.verify_tls)
            if not html:
                break
            all_rows_on_page = self.parse_listing(html, [])
            if not all_rows_on_page:
                break
            for item in self.parse_listing(html, keywords_lower):
                merged.setdefault(item["tender_id"], item)
            if f"page={page_idx + 1}" not in html and "pager__item--next" not in html and "pager-next" not in html:
                break

        tenders = list(merged.values())
        max_detail = int(self.config.get("max_detail_fetches", 10))
        detail_count = 0
        for tender in tenders:
            if detail_count >= max_detail:
                break
            detail_url = tender.get("url") or ""
            if not detail_url or detail_url == base or tender.get("pdf_url"):
                continue
            detail_html = fetch_html(detail_url, label=self.source_id, verify_tls=self.verify_tls)
            detail_count += 1
            if detail_html:
                enrich_bhel_tender_from_detail(tender, detail_html, detail_url)

        logger.info("[%s] %d matching tender(s) for %s", self.source_id, len(tenders), keywords_lower or "*")
        return tenders


def parse_bhel_detail_html(html: str | None, base_url: str = "") -> dict[str, Any]:
    """Extract direct NIT PDF links, EMD, and Estimated Value from a BHEL tender detail page."""
    if not html:
        return {}
    soup = BeautifulSoup(html, "html.parser")
    out: dict[str, Any] = {}

    for link in soup.find_all("a", href=True):
        href = (link.get("href") or "").strip()
        if not href or href.lower().startswith("javascript:"):
            continue
        resolved = urllib.parse.urljoin(base_url, href)
        if urllib.parse.urlparse(resolved.lower()).path.endswith(".pdf"):
            out["pdf_url"] = resolved
            break

    text = soup.get_text(" ", strip=True)
    emd_m = re.search(
        r"(?:EMD|Earnest\s+Money(?:\s+Deposit)?)\s*(?:\([^)]*\))?\s*[:\-]\s*([^|;\n]{1,60})",
        text,
        re.IGNORECASE,
    )
    if emd_m:
        chunk = emd_m.group(1).strip()
        if re.search(r"\b(?:nil|none|not\s+applicable|n/?a|exempt(?:ed)?)\b", chunk, re.IGNORECASE):
            out["emd_amount"] = 0.0
            out["emd_exemption"] = "yes"
        else:
            amt, _ = parse_amount_with_unit(chunk)
            if amt is not None and amt >= 0:
                out["emd_amount"] = float(amt)

    val_m = re.search(
        r"(?:Estimated\s+(?:Cost|Value)|Tender\s+Value)\s*(?:\([^)]*\))?\s*[:\-]\s*([^|;\n]{1,60})",
        text,
        re.IGNORECASE,
    )
    if val_m:
        amt, _ = parse_amount_with_unit(val_m.group(1))
        if amt is not None and amt >= 1000:
            out["est_value"] = float(amt)

    return out


def enrich_bhel_tender_from_detail(tender: dict[str, Any], html: str, base_url: str) -> None:
    """Apply parsed BHEL detail-page fields onto a normalized tender dict."""
    info = parse_bhel_detail_html(html, base_url=base_url)
    if info.get("pdf_url"):
        tender["pdf_url"] = info["pdf_url"]
    if info.get("est_value") and not tender.get("est_value"):
        tender["est_value"] = info["est_value"]
    if "emd_amount" in info:
        tender["emd_amount"] = info["emd_amount"]
        raw = tender.setdefault("raw_data", {})
        raw["emd_verified"] = True
        if info.get("emd_exemption"):
            raw["emd_exemption"] = info["emd_exemption"]


__all__: list[str] = ["BHELAdapter", "parse_bhel_detail_html", "parse_description_cell"]
