"""Public listing adapters for BDL (abcProcure / Open Tenders) and RailTel (e-Nivida).

Both adapters inspect strictly un-gated public tender tables (HTTP first, then
Playwright under the shared portal browser lock for AJAX-rendered public tables)
and stop cleanly without retrying or bypassing if a CAPTCHA or login gate is
presented.
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from gemsentry.constants import logger
from gemsentry.parsing.amounts import parse_amount_with_unit
from gemsentry.sources.base import BaseAdapter
from gemsentry.sources.gepnic import _BROWSER_LOCK
from gemsentry.sources.http import USER_AGENT, canonicalize_request_url, fetch_html
from gemsentry.textutils import _parse_inr_amount

_HEADER_HINTS = (
    ("tender no", "tender_no"),
    ("nit no", "tender_no"),
    ("enquiry no", "tender_no"),
    ("bid no", "tender_no"),
    ("reference", "tender_no"),
    ("ref no", "tender_no"),
    ("department", "org"),
    ("division", "org"),
    ("region", "org"),
    ("unit", "org"),
    ("organisation", "org"),
    ("organization", "org"),
    ("description", "title"),
    ("brief", "title"),
    ("name of work", "title"),
    ("subwork", "title"),
    ("tender title", "title"),
    ("title", "title"),
    ("closing", "closing"),
    ("due date", "closing"),
    ("submission", "closing"),
    ("end date", "closing"),
    ("last date", "closing"),
    ("estimated", "est_value"),
    ("tender value", "est_value"),
    ("emd", "emd"),
    ("publish", "published"),
    ("start date", "published"),
)

_ID_CLEAN_RX = re.compile(r"[^A-Za-z0-9/_-]+")


class PublicPortalTableAdapter(BaseAdapter):
    """Generic un-gated public tender table adapter with safe Playwright AJAX fallback."""

    implemented = True
    portal_prefix: str = "EXT"
    fallback_urls: tuple[str, ...] = ()
    open_view_labels: tuple[str, ...] = (
        "Live Tenders",
        "Active Tenders",
        "Open Tenders",
        "Tender Free View",
        "All Tenders",
    )

    @property
    def verify_tls(self) -> bool:
        return bool(self.config.get("verify_tls", True))

    def candidate_urls(self) -> list[str]:
        urls = [self.url, *self.fallback_urls]
        out: list[str] = []
        for u in urls:
            clean = (u or "").strip()
            if clean and clean not in out:
                out.append(clean)
        return out

    def fetch_active_tenders(self, keywords: list[str], max_pages: int = 5) -> list[dict[str, Any]]:
        keywords_lower = [k.lower().strip() for k in (keywords or []) if k and k.strip()]
        merged: dict[str, dict[str, Any]] = {}

        for target_url in self.candidate_urls():
            logger.info("[%s] fetching %s", self.source_id, target_url)
            html = fetch_html(target_url, label=self.source_id, verify_tls=self.verify_tls)
            if html:
                for item in self.parse_listing(html, keywords_lower, base_url=target_url):
                    merged.setdefault(item["tender_id"], item)
            if merged:
                break

        if not merged:
            pages = self._browser_fetch(max_pages=max(1, min(int(max_pages or 3), 5)))
            for snap_url, page_html in pages:
                for item in self.parse_listing(page_html, keywords_lower, base_url=snap_url):
                    merged.setdefault(item["tender_id"], item)

        tenders = list(merged.values())
        logger.info("[%s] %d matching tender(s) for %s", self.source_id, len(tenders), keywords_lower or "*")
        return tenders

    def _browser_fetch(self, max_pages: int = 3) -> list[tuple[str, str]]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.debug("[%s] playwright unavailable for AJAX table render", self.source_id)
            return []

        snapshots: list[tuple[str, str]] = []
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
                        for target_url in self.candidate_urls():
                            try:
                                page.goto(canonicalize_request_url(target_url), timeout=25000, wait_until="domcontentloaded")
                                page.wait_for_timeout(1800)
                                for label in self.open_view_labels:
                                    loc = page.locator(f"text={label}").first
                                    if loc.count() > 0 and loc.is_visible():
                                        loc.click(timeout=4000)
                                        page.wait_for_timeout(1800)
                                        break
                                html = page.content() or ""
                                if self._is_gated_without_table(html):
                                    logger.warning("[%s] CAPTCHA or login gate on %s; stopping cleanly.", self.source_id, target_url)
                                    continue
                                snapshots.append((target_url, html))
                                if self._find_listing_table(BeautifulSoup(html, "html.parser")) is not None:
                                    break
                            except Exception as nav_exc:
                                logger.debug("[%s] navigation skipped (%s): %s", self.source_id, target_url, nav_exc)
                    finally:
                        browser.close()
            except Exception as exc:
                logger.warning("[%s] browser fetch failed: %s", self.source_id, exc)
        return snapshots

    @classmethod
    def _is_gated_without_table(cls, html: str) -> bool:
        low = (html or "").lower()
        if not any(tok in low for tok in ("captcha", "enter verification code", "digital signature", "dsc login")):
            return False
        soup = BeautifulSoup(html or "", "html.parser")
        return cls._find_listing_table(soup) is None

    @staticmethod
    def _find_listing_table(soup: BeautifulSoup):
        best = None
        best_rows = 0
        for table in soup.find_all("table"):
            text = table.get_text(" ", strip=True).lower()
            has_signal = (
                any(k in text for k in ("tender", "nit", "enquiry", "bid"))
                and any(k in text for k in ("date", "closing", "due", "submission"))
                and any(k in text for k in ("description", "title", "work", "brief"))
            )
            if not has_signal:
                continue
            rc = len(table.find_all("tr"))
            if rc >= 2 and rc > best_rows:
                best = table
                best_rows = rc
        return best

    @staticmethod
    def _column_map(table):
        for row in table.find_all("tr")[:4]:
            cells = row.find_all("th") or row.find_all("td")
            if len(cells) < 3:
                continue
            mapping: dict[str, int] = {}
            for idx, cell in enumerate(cells):
                label = cell.get_text(" ", strip=True).lower()
                for hint, logical in _HEADER_HINTS:
                    if hint in label and logical not in mapping:
                        mapping[logical] = idx
            if "title" in mapping and len(mapping) >= 2:
                return mapping, row
        return {"tender_no": 0, "title": 1, "closing": 2}, None

    @staticmethod
    def _cell_str(cells, columns: dict[str, int], name: str) -> str:
        idx = columns.get(name)
        if idx is None or idx >= len(cells):
            return ""
        return " ".join(cells[idx].get_text(" ", strip=True).split())

    def parse_listing(self, html: str | None, keywords_lower: list[str], base_url: str | None = None) -> list[dict[str, Any]]:
        if not html:
            return []
        soup = BeautifulSoup(html, "html.parser")
        table = self._find_listing_table(soup)
        if table is None:
            return []

        columns, header_row = self._column_map(table)
        root_url = base_url or self.url
        tenders: list[dict[str, Any]] = []
        seen: set[str] = set()

        for row in table.find_all("tr"):
            if row is header_row:
                continue
            cells = row.find_all("td")
            if len(cells) < 3:
                continue
            title = self._cell_str(cells, columns, "title")
            raw_no = self._cell_str(cells, columns, "tender_no")
            if not title or title.lower() in {"no records found", "no tenders found", "no data available in table", "nil"}:
                continue
            if "description" in title.lower() and "tender" in raw_no.lower():
                continue

            org = self._cell_str(cells, columns, "org")
            buyer_org = f"{self.portal_prefix} - {org}" if org and not org.upper().startswith(self.portal_prefix) else (org or self.source_name)
            haystack = f"{title} {buyer_org} {raw_no}"
            if not self.matches_keywords(haystack, keywords_lower):
                continue

            clean_no = _ID_CLEAN_RX.sub("_", raw_no.strip()).strip("_")
            if clean_no and len(clean_no) >= 3:
                tid = clean_no if clean_no.upper().startswith(f"{self.portal_prefix}_") else f"{self.portal_prefix}_{clean_no}"
            else:
                tid = f"{self.portal_prefix}_{hashlib.sha1(title.encode('utf-8')).hexdigest()[:12]}"
            if tid in seen:
                continue
            seen.add(tid)

            est_raw = self._cell_str(cells, columns, "est_value")
            est_amt, _ = parse_amount_with_unit(est_raw)
            if est_amt is None:
                est_amt = _parse_inr_amount(est_raw)

            emd_raw = self._cell_str(cells, columns, "emd")
            emd_amt, _ = parse_amount_with_unit(emd_raw)
            if emd_amt is None:
                emd_amt = _parse_inr_amount(emd_raw)
            emd_present = "emd" in columns and bool(emd_raw)
            if emd_amt is None and emd_present and re.search(r"\b(?:nil|none|na|n/a|0)\b", emd_raw, re.I):
                emd_amt = 0.0

            row_url = root_url
            pdf_url = ""
            for a in row.find_all("a", href=True):
                href = (a.get("href") or "").strip()
                if not href or href.lower().startswith("javascript:"):
                    continue
                resolved = canonicalize_request_url(urllib.parse.urljoin(root_url, href))
                if urllib.parse.urlparse(resolved.lower()).path.endswith(".pdf"):
                    pdf_url = pdf_url or resolved
                if row_url == root_url:
                    row_url = resolved

            tenders.append(
                self.normalize_tender(
                    tender_id=tid,
                    title=title,
                    buyer_org=buyer_org,
                    closing_date=self._cell_str(cells, columns, "closing"),
                    published_date=self._cell_str(cells, columns, "published"),
                    est_value=float(est_amt or 0.0),
                    emd_amount=float(emd_amt or 0.0),
                    url=row_url,
                    pdf_url=pdf_url,
                    matched_keywords=self.matched_keywords(haystack, keywords_lower),
                    raw_data={
                        "tender_no": raw_no,
                        "emd_verified": emd_amt is not None,
                        "emd_exemption": "yes" if emd_amt == 0.0 and emd_present else "",
                    },
                )
            )
        return tenders


class BDLAdapter(PublicPortalTableAdapter):
    """Bharat Dynamics Limited public tenders (bdltenders.abcprocure.com / bdl-india.in)."""

    portal_prefix = "BDL"
    fallback_urls = ("https://bdl-india.in/tenders",)


class RailTelAdapter(PublicPortalTableAdapter):
    """RailTel Corporation public e-Nivida / corporate active tenders."""

    portal_prefix = "RAILTEL"
    fallback_urls = ("https://www.railtel.in/tenders/active-tenders.html",)


__all__ = ["BDLAdapter", "PublicPortalTableAdapter", "RailTelAdapter"]
