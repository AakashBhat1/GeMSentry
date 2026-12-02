"""Adapter for Hindustan Aeronautics Limited (HAL) e-Procurement (TenderWizard).

HAL hosts live procurement across all divisions (Aircraft, Helicopter, Engine,
Avionics, Accessories, Overhaul, Korwa, Nasik, Hyderabad, Bengaluru) on the
Antares TenderWizard portal at ``https://eproc.hal-india.co.in/HAL/``.

The landing page typically serves a small auto-submitting form into the
TenderWizard servlet, where the public **"Go to Tender Free View"** / **"Tender
Free View"** action lists active tenders without requiring vendor login or a
Digital Signature Certificate (DSC).

This adapter tries plain HTTP first (in case a reverse proxy or direct servlet
URL renders the listing) and escalates to Playwright under the shared portal
browser lock to navigate through the auto-submit landing page into Tender Free
View and paginate up to ``max_pages``.
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from gemsentry.constants import logger
from gemsentry.sources.base import BaseAdapter
from gemsentry.sources.gepnic import _BROWSER_LOCK
from gemsentry.sources.http import USER_AGENT, canonicalize_request_url, fetch_html
from gemsentry.textutils import _parse_inr_amount

FREE_VIEW_LABELS = (
    "Go to Tender Free View",
    "Tender Free View",
    "Free View",
    "All Tenders",
    "Active Tenders",
)

NEXT_PAGE_SELECTORS = (
    "a:has-text('Next')",
    "input[value*='Next' i]",
    "a[title*='Next' i]",
    "a#linkFwd",
)

_HEADER_HINTS = (
    ("tender no", "tender_no"),
    ("nit no", "tender_no"),
    ("enquiry no", "tender_no"),
    ("reference no", "tender_no"),
    ("ref no", "tender_no"),
    ("department", "division"),
    ("division", "division"),
    ("region", "division"),
    ("unit", "division"),
    ("organisation", "division"),
    ("description", "title"),
    ("subwork", "title"),
    ("brief", "title"),
    ("tender title", "title"),
    ("work / item", "title"),
    ("title", "title"),
    ("due date", "closing"),
    ("closing", "closing"),
    ("submission", "closing"),
    ("end date", "closing"),
    ("last date", "closing"),
    ("estimated", "est_value"),
    ("tender value", "est_value"),
    ("emd", "emd"),
    ("request", "published"),
    ("publish", "published"),
    ("nit date", "published"),
)

_TENDER_NO_CLEAN_RX = re.compile(r"[^A-Za-z0-9/_-]+")


class HALAdapter(BaseAdapter):
    """Fetch public active tenders from HAL's TenderWizard Free View listing."""

    implemented = True

    @property
    def verify_tls(self) -> bool:
        return bool(self.config.get("verify_tls", True))

    def fetch_active_tenders(self, keywords: list[str], max_pages: int = 5) -> list[dict[str, Any]]:
        keywords_lower = [k.lower().strip() for k in (keywords or []) if k and k.strip()]
        logger.info("[%s] fetching %s", self.source_id, self.url)

        html = fetch_html(self.url, label=self.source_id, verify_tls=self.verify_tls)
        tenders = self.parse_listing(html, keywords_lower) if html else []

        if not tenders:
            pages_html = self._browser_fetch_pages(max_pages=max(1, min(int(max_pages or 5), 10)))
            merged: dict[str, dict[str, Any]] = {}
            for page_html in pages_html:
                for item in self.parse_listing(page_html, keywords_lower):
                    merged.setdefault(item["tender_id"], item)
            tenders = list(merged.values())

        logger.info("[%s] %d matching tender(s) for %s", self.source_id, len(tenders), keywords_lower or "*")
        return tenders

    def _browser_fetch_pages(self, max_pages: int = 3) -> list[str]:
        """Navigate HAL TenderWizard auto-submit -> Tender Free View -> paginate."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.warning("[%s] playwright unavailable for HAL TenderWizard navigation", self.source_id)
            return []

        collected: list[str] = []
        with _BROWSER_LOCK:
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
                    try:
                        context = browser.new_context(
                            user_agent=USER_AGENT,
                            ignore_https_errors=not self.verify_tls,
                            locale="en-IN",
                            timezone_id="Asia/Kolkata",
                        )
                        page = context.new_page()
                        page.goto(
                            canonicalize_request_url(self.url),
                            timeout=30000,
                            wait_until="domcontentloaded",
                        )
                        # Allow TenderWizard's onload auto-submitting form to redirect.
                        page.wait_for_timeout(2000)

                        target_page = self._enter_free_view(context, page)
                        for page_idx in range(max_pages):
                            html = self._collect_frames_html(target_page)
                            if html:
                                if "captcha" in html.lower() and not self._find_listing_table(
                                    BeautifulSoup(html, "html.parser")
                                ):
                                    logger.warning(
                                        "[%s] CAPTCHA gate encountered on page %d; stopping cleanly.",
                                        self.source_id,
                                        page_idx + 1,
                                    )
                                    break
                                collected.append(html)

                            if page_idx + 1 >= max_pages:
                                break
                            if not self._click_next(target_page):
                                break
                    finally:
                        browser.close()
            except Exception as exc:
                logger.warning("[%s] browser fetch failed: %s", self.source_id, exc)
        return collected

    def _enter_free_view(self, context, page):
        """Click 'Go to Tender Free View' (handling same-page, frame, or popup)."""
        for label in FREE_VIEW_LABELS:
            selector = f"text={label}"
            try:
                loc = page.locator(selector).first
                if loc.count() == 0:
                    continue
                logger.info("[%s] clicking '%s'", self.source_id, label)
                pages_before = len(context.pages)
                loc.click(timeout=5000)
                page.wait_for_timeout(2500)
                if len(context.pages) > pages_before:
                    popup = context.pages[-1]
                    popup.wait_for_load_state("domcontentloaded", timeout=15000)
                    return popup
                return page
            except Exception:
                continue
        return page

    @staticmethod
    def _collect_frames_html(page) -> str:
        """Combine main document HTML and any child frames (TenderWizard uses framesets/iframes)."""
        parts = []
        try:
            parts.append(page.content())
        except Exception:
            pass
        for frame in getattr(page, "frames", ()):
            if frame == page.main_frame:
                continue
            try:
                fhtml = frame.content()
                if fhtml and "<table" in fhtml.lower():
                    parts.append(fhtml)
            except Exception:
                continue
        return "\n".join(parts)

    @staticmethod
    def _click_next(page) -> bool:
        for sel in NEXT_PAGE_SELECTORS:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click(timeout=5000)
                    page.wait_for_timeout(2000)
                    return True
            except Exception:
                continue
        return False

    # -- parsing ---------------------------------------------------------

    def parse_listing(self, html: str | None, keywords_lower: list[str]) -> list[dict[str, Any]]:
        """Parse TenderWizard Free View HTML table rows into normalized tenders."""
        if not html:
            return []

        soup = BeautifulSoup(html, "html.parser")
        table = self._find_listing_table(soup)
        if table is None:
            logger.debug("[%s] no listing table found in response", self.source_id)
            return []

        columns, header_row = self._column_map(table)
        tenders: list[dict[str, Any]] = []
        seen: set[str] = set()

        for row in table.find_all("tr"):
            if row is header_row:
                continue
            cells = row.find_all("td")
            if len(cells) < 4:
                continue

            raw_title = self._text(cells, columns, "title")
            raw_no = self._text(cells, columns, "tender_no")
            if not raw_title or raw_title.lower() in {"no records found", "no tenders found", "nil"}:
                continue
            # Guard against repeating header rows inside paginated TenderWizard tables
            if "tender no" in raw_no.lower() and ("description" in raw_title.lower() or "subwork" in raw_title.lower()):
                continue

            division = self._text(cells, columns, "division")
            buyer_org = f"HAL - {division}" if division and not division.upper().startswith("HAL") else (division or "HAL")

            haystack = f"{raw_title} {buyer_org} {raw_no}"
            if not self.matches_keywords(haystack, keywords_lower):
                continue

            tender_id = self._build_tender_id(raw_no, raw_title)
            if tender_id in seen:
                continue
            seen.add(tender_id)

            est_val = _parse_inr_amount(self._text(cells, columns, "est_value")) or 0.0
            raw_emd_str = self._text(cells, columns, "emd")
            emd_val = _parse_inr_amount(raw_emd_str)
            emd_present = "emd" in columns and bool(raw_emd_str)
            if emd_val is None and emd_present and re.search(r"\b(?:nil|none|na|n/a|0)\b", raw_emd_str, re.I):
                emd_val = 0.0
            row_url, pdf_url = self._extract_links(row)

            tenders.append(
                self.normalize_tender(
                    tender_id=tender_id,
                    title=raw_title,
                    buyer_org=buyer_org,
                    closing_date=self._text(cells, columns, "closing"),
                    published_date=self._text(cells, columns, "published"),
                    est_value=float(est_val),
                    emd_amount=float(emd_val or 0.0),
                    url=row_url,
                    pdf_url=pdf_url,
                    matched_keywords=self.matched_keywords(haystack, keywords_lower),
                    raw_data={
                        "tender_no": raw_no,
                        "division": division,
                        "emd_verified": emd_val is not None,
                        "emd_exemption": "yes" if emd_val == 0.0 and emd_present else "",
                    },
                )
            )

        return tenders

    @staticmethod
    def _find_listing_table(soup: BeautifulSoup):
        best = None
        best_rows = 0
        for table in soup.find_all("table"):
            text = table.get_text(" ", strip=True).lower()
            has_header_signal = (
                ("tender" in text or "nit" in text or "enquiry" in text)
                and ("date" in text or "closing" in text or "due" in text)
                and ("description" in text or "subwork" in text or "title" in text or "brief" in text)
            )
            if not has_header_signal:
                continue
            row_count = len(table.find_all("tr"))
            if row_count >= 2 and row_count > best_rows:
                best = table
                best_rows = row_count
        return best

    @staticmethod
    def _column_map(table):
        for row in table.find_all("tr")[:4]:
            cells = row.find_all("th") or row.find_all("td")
            if len(cells) < 4:
                continue
            mapping: dict[str, int] = {}
            for idx, cell in enumerate(cells):
                label = cell.get_text(" ", strip=True).lower()
                for hint, logical in _HEADER_HINTS:
                    if hint in label and logical not in mapping:
                        mapping[logical] = idx
            if "title" in mapping and ("tender_no" in mapping or "closing" in mapping) and len(mapping) >= 3:
                return mapping, row
        # Fallback TenderWizard Free View layout: Sl.No | Division | Tender No | Description | Due Date
        return {"division": 1, "tender_no": 2, "title": 3, "closing": 4}, None

    @staticmethod
    def _text(cells, columns: dict[str, int], name: str) -> str:
        idx = columns.get(name)
        if idx is None or idx >= len(cells):
            return ""
        return " ".join(cells[idx].get_text(" ", strip=True).split())

    def _build_tender_id(self, raw_no: str, raw_title: str) -> str:
        clean_no = _TENDER_NO_CLEAN_RX.sub("_", (raw_no or "").strip()).strip("_")
        if clean_no and len(clean_no) >= 3:
            if clean_no.upper().startswith("HAL_"):
                return clean_no
            return f"HAL_{clean_no}"
        digest = hashlib.sha1(raw_title.encode("utf-8")).hexdigest()[:12]
        return f"HAL_{digest}"

    def _extract_links(self, row) -> tuple[str, str]:
        row_url = self.url
        pdf_url = ""
        for a in row.find_all("a", href=True):
            href = (a.get("href") or "").strip()
            if not href or href.lower().startswith("javascript:"):
                continue
            resolved = canonicalize_request_url(urllib.parse.urljoin(self.url, href))
            if resolved.lower().endswith(".pdf"):
                pdf_url = pdf_url or resolved
            if row_url == self.url:
                row_url = resolved
        return row_url, pdf_url


__all__: list[str] = ["HALAdapter"]
