"""Adapter for NIC GePNIC e-procurement portals.

GePNIC powers defproc.gov.in, eprocurebel.co.in, eprocure.gov.in, the state
portals and many PSU sites. They expose both ``FrontEndLatestActiveTenders``
(newly published active tenders with full bidding windows) and
``FrontEndListTendersbyDate`` (whose default landing tab is only "Closing Today"
until "Closing within 14 days" is selected in a browser session).

This adapter queries both endpoints over plain HTTP, filters out rows that have
already closed or expire within 24 hours so "Closing Today" noise never hides
longer-window bids, and escalates to Playwright with pagination up to
``max_pages`` when HTTP yields no actionable rows.
"""

import datetime
import hashlib
import re
import threading
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from gemsentry.constants import logger
from gemsentry.dateparse import parse_gem_date
from gemsentry.parsing.amounts import parse_amount_with_unit
from gemsentry.sources.base import BaseAdapter
from gemsentry.sources.http import USER_AGENT, canonicalize_request_url, fetch_html
from gemsentry.textutils import _parse_inr_amount

DATE_LIST_QUERY = "page=FrontEndListTendersbyDate&service=page"
LATEST_ACTIVE_QUERY = "page=FrontEndLatestActiveTenders&service=page"
DEFAULT_APP_PATH = "/nicgep/app"

# Tender ids look like 2026_NAVY_781162_1 / 2026_MES_778293_1.
TENDER_ID_RX = re.compile(r"\b20\d{2}_[A-Za-z0-9_]+\b")
# GePNIC often formats cells as "[Title] [Ref.No] [Tender_ID]"
_TRAILING_REF_BRACKET_RX = re.compile(r"\]\s*\[\s*([^\[\]]*?)\s*\]?\s*$")

# Playwright's sync API is not designed for concurrent use, and each call
# launches a full Chromium. Serialise the fallback so a wide fan-out cannot
# spawn one browser per portal at the same time.
_BROWSER_LOCK = threading.Lock()

# Header text fragment -> logical column name.
_HEADER_HINTS = (
    ("publish", "published"),
    ("closing", "closing"),
    ("submission", "closing"),
    ("opening", "opening"),
    ("title", "title"),
    ("tender id", "title"),
    ("organisation", "org"),
    ("organization", "org"),
)

# Layout used when a table has no usable header row.
_POSITIONAL_COLUMNS = {"published": 1, "closing": 2, "opening": 3, "title": 4, "org": 5}

_NEXT_SELECTORS = (
    "a#linkFwd",
    "a#loadNext",
    "a[title*='Next' i]",
    "a:has-text('Next')",
)


def _is_actionable_closing(closing_date: str, now: datetime.datetime | None = None, min_hours: float = 24.0) -> bool:
    """False when a row's closing date is parseable and closes in < ``min_hours``.

    GePNIC's unclicked ``FrontEndListTendersbyDate`` tab serves only "Closing
    Today" rows. Treating those as a successful HTTP harvest suppressed the
    Playwright fallback while ``ingest_external_tenders`` immediately rejected
    every single one of them on ``min_days_to_bid``.
    """
    end_dt = parse_gem_date(closing_date)
    if end_dt is None:
        return True
    ref = now or datetime.datetime.now()
    return (end_dt - ref).total_seconds() >= min_hours * 3600.0


class GePNICAdapter(BaseAdapter):
    """Fetch active tenders from a GePNIC portal's active & date listings."""

    implemented = True

    def __init__(self, source_config: dict[str, Any]):
        super().__init__(source_config)
        self.app_url = self._resolve_app_url(self.url)
        self.date_list_url = f"{self.app_url}?{DATE_LIST_QUERY}"
        self.latest_active_url = f"{self.app_url}?{LATEST_ACTIVE_QUERY}"
        self._active_keywords_lower: list[str] = []
        self._session_details: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _resolve_app_url(configured_url: str) -> str:
        """Return the portal's Tapestry ``.../app`` endpoint."""
        parsed = urllib.parse.urlparse(canonicalize_request_url(configured_url))
        base = f"{parsed.scheme or 'https'}://{parsed.netloc}"
        path = (parsed.path or "").rstrip("/")
        if path.endswith("/app"):
            return f"{base}{path}"
        return f"{base}{DEFAULT_APP_PATH}"

    def fetch_active_tenders(self, keywords: list[str], max_pages: int = 5) -> list[dict[str, Any]]:
        keywords_lower = [k.lower().strip() for k in (keywords or []) if k and k.strip()]
        self._active_keywords_lower = keywords_lower
        self._session_details = {}
        bounded_pages = max(1, min(int(max_pages or 5), 10))
        merged: dict[str, dict[str, Any]] = {}

        logger.info("[%s] fetching %s", self.source_id, self.date_list_url)
        date_html = fetch_html(self.date_list_url, label=self.source_id, verify_tls=self.verify_tls)
        if date_html:
            for item in self.parse_listing(date_html, keywords_lower):
                if _is_actionable_closing(item.get("closing_date", "")):
                    merged.setdefault(item["tender_id"], item)
            # Only hit the second endpoint when the host actually responded;
            # avoids doubling timeout latency against an unreachable portal.
            logger.info("[%s] fetching %s", self.source_id, self.latest_active_url)
            latest_html = fetch_html(self.latest_active_url, label=self.source_id, verify_tls=self.verify_tls)
            if latest_html:
                for item in self.parse_listing(latest_html, keywords_lower):
                    if _is_actionable_closing(item.get("closing_date", "")):
                        merged.setdefault(item["tender_id"], item)

        if not merged:
            pages_html = self._browser_fetch(max_pages=bounded_pages)
            if isinstance(pages_html, str):
                pages_html = [pages_html]
            for page_html in pages_html or ():
                for item in self.parse_listing(page_html, keywords_lower):
                    if _is_actionable_closing(item.get("closing_date", "")):
                        merged.setdefault(item["tender_id"], item)

        # Apply any un-gated HTML detail tables harvested during the browser session,
        # or fetch direct non-session detail links over HTTP when available.
        max_http_details = int(self.config.get("max_detail_fetches", 8))
        http_details_fetched = 0
        for tid, item in merged.items():
            if tid in self._session_details:
                apply_gepnic_detail(item, self._session_details[tid])
                continue
            detail_url = item.get("url") or ""
            raw = item.get("raw_data") or {}
            if (
                http_details_fetched < max_http_details
                and detail_url
                and detail_url not in (self.url, self.app_url, self.latest_active_url, self.date_list_url)
                and not raw.get("session_url")
                and "frontendviewtender" in detail_url.lower()
            ):
                dhtml = fetch_html(detail_url, label=self.source_id, verify_tls=self.verify_tls)
                http_details_fetched += 1
                if dhtml:
                    parsed_detail = parse_gepnic_detail_html(dhtml)
                    if parsed_detail:
                        apply_gepnic_detail(item, parsed_detail)

        tenders = list(merged.values())
        logger.info("[%s] %d matching tender(s) for %s", self.source_id, len(tenders), keywords_lower or "*")
        return tenders

    @property
    def verify_tls(self) -> bool:
        """Per-source TLS opt-out; default on. See HtmlTableAdapter.verify_tls."""
        return bool(self.config.get("verify_tls", True))

    def _browser_fetch(self, max_pages: int = 3) -> list[str]:
        """Render 'Closing within 14 days' + 'Latest Active Tenders' in Chromium and paginate."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.warning("[%s] playwright unavailable for browser fallback", self.source_id)
            return []

        snapshots: list[str] = []
        with _BROWSER_LOCK:
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
                    try:
                        page = browser.new_page(user_agent=USER_AGENT)
                        # 1. Date listing -> "Closing within 14 days"
                        page.goto(
                            canonicalize_request_url(self.date_list_url),
                            timeout=30000,
                            wait_until="domcontentloaded",
                        )
                        page.wait_for_timeout(1000)
                        for label in ("Closing within 14 days", "Closing within 7 days"):
                            if page.query_selector(f"text={label}"):
                                logger.info("[%s] clicking '%s'", self.source_id, label)
                                page.click(f"text={label}")
                                page.wait_for_timeout(1800)
                                break
                        self._collect_paginated(page, snapshots, max_pages=max_pages)

                        # 2. Latest active tenders (newly published bids closing >14 days out)
                        try:
                            page.goto(
                                canonicalize_request_url(self.latest_active_url),
                                timeout=20000,
                                wait_until="domcontentloaded",
                            )
                            page.wait_for_timeout(1000)
                            if "captcha" not in (page.content() or "").lower():
                                self._collect_paginated(page, snapshots, max_pages=max_pages)
                        except Exception as lat_exc:
                            logger.debug("[%s] latest-active tab skipped: %s", self.source_id, lat_exc)

                        # 3. Same-session un-gated HTML detail harvest for matched rows.
                        # Never clicks CAPTCHA-gated ZIP/PDF download links -- only reads
                        # the Tapestry HTML summary tables (Tender Value, EMD, Exemption, Scope).
                        self._harvest_session_details(page, snapshots)
                    finally:
                        browser.close()
            except Exception as exc:
                logger.warning("[%s] browser fallback failed: %s", self.source_id, exc)
        return snapshots

    @staticmethod
    def _collect_paginated(page, out: list[str], max_pages: int = 3) -> None:
        seen_digests: set[str] = set()
        for page_idx in range(max(1, max_pages)):
            html = page.content()
            if not html:
                break
            digest = hashlib.sha1(html.encode("utf-8", errors="ignore")).hexdigest()
            if digest in seen_digests:
                break
            seen_digests.add(digest)
            out.append(html)
            if page_idx + 1 >= max_pages:
                break
            advanced = False
            for sel in _NEXT_SELECTORS:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible():
                        loc.click(timeout=5000)
                        page.wait_for_timeout(1500)
                        advanced = True
                        break
                except Exception:
                    continue
            if not advanced:
                break

    # -- parsing ---------------------------------------------------------

    def parse_listing(self, html: str, keywords_lower: list[str]) -> list[dict[str, Any]]:
        """Parse a GePNIC listing table into normalized tenders."""
        if not html:
            return []

        soup = BeautifulSoup(html, "html.parser")
        table = self._find_listing_table(soup)
        if table is None:
            logger.debug("[%s] no listing table found in response", self.source_id)
            return []

        columns, header_row = self._column_map(table)
        tenders: list[dict[str, Any]] = []
        seen: set = set()

        for row in table.find_all("tr"):
            if row is header_row:
                continue
            cells = row.find_all("td")
            if len(cells) < 5:
                continue

            title_cell = self._cell(cells, columns, "title")
            org_cell = self._cell(cells, columns, "org")
            raw_title = title_cell.get_text(separator=" ", strip=True) if title_cell else ""
            if not raw_title or raw_title.lower().startswith("no tenders found"):
                continue

            org_chain = org_cell.get_text(separator=" ", strip=True) if org_cell else self.source_name
            haystack = f"{raw_title} {org_chain}"
            if not self.matches_keywords(haystack, keywords_lower):
                continue

            tender_id = self._tender_id(raw_title)
            if tender_id in seen:
                continue
            seen.add(tender_id)

            clean_title, ref_no = self._clean_title_and_ref(raw_title)
            public_url, session_url = self._row_urls(title_cell, row)
            raw_extra: dict[str, Any] = {}
            if ref_no:
                raw_extra["reference_no"] = ref_no
            if session_url:
                raw_extra["session_url"] = session_url

            tenders.append(
                self.normalize_tender(
                    tender_id=tender_id,
                    title=clean_title or raw_title,
                    buyer_org=org_chain,
                    closing_date=self._text(cells, columns, "closing"),
                    published_date=self._text(cells, columns, "published"),
                    url=public_url,
                    matched_keywords=self.matched_keywords(haystack, keywords_lower),
                    raw_data=raw_extra,
                )
            )

        return tenders

    def _find_listing_table(self, soup: BeautifulSoup):
        table = soup.find("table", {"id": "table"}) or soup.find("table", {"class": "list_table"})
        if table is not None:
            return table
        for candidate in soup.find_all("table"):
            text = candidate.get_text()
            if "Title" in text and "Date" in text:
                return candidate
        return None

    def _column_map(self, table):
        for row in table.find_all("tr")[:3]:
            cells = row.find_all("th") or row.find_all("td")
            if len(cells) < 4:
                continue
            mapping: dict[str, int] = {}
            for index, cell in enumerate(cells):
                label = cell.get_text(" ", strip=True).lower()
                for hint, name in _HEADER_HINTS:
                    if hint in label and name not in mapping:
                        mapping[name] = index
            if "title" in mapping and len(mapping) >= 3:
                return mapping, row
        return dict(_POSITIONAL_COLUMNS), None

    @staticmethod
    def _cell(cells, columns: dict[str, int], name: str):
        index = columns.get(name)
        if index is None or index >= len(cells):
            return None
        return cells[index]

    def _text(self, cells, columns: dict[str, int], name: str) -> str:
        cell = self._cell(cells, columns, name)
        return cell.get_text(strip=True) if cell else ""

    def _tender_id(self, raw_title: str) -> str:
        match = TENDER_ID_RX.search(raw_title)
        if match:
            return match.group(0)
        digest = hashlib.sha1(raw_title.encode("utf-8")).hexdigest()[:12]
        return f"{self.source_id}_{digest}"

    @classmethod
    def _clean_title_and_ref(cls, raw_title: str) -> tuple[str, str]:
        without_id = TENDER_ID_RX.sub("", raw_title).strip(" []-|")
        ref_no = ""
        m = _TRAILING_REF_BRACKET_RX.search(without_id)
        if m:
            ref_no = m.group(1).strip()
            without_id = without_id[:m.start()].strip(" []-|")
        # Strip unmatched trailing "] [" fragments left by empty GePNIC ref brackets
        without_id = re.sub(r"\]\s*\[\s*$", "", without_id).strip(" []-|")
        return without_id, ref_no

    @classmethod
    def _clean_title(cls, raw_title: str) -> str:
        clean, _ = cls._clean_title_and_ref(raw_title)
        return clean

    def _row_urls(self, title_cell, row) -> tuple[str, str]:
        link = (title_cell.find("a") if title_cell else None) or row.find("a")
        href = link.get("href") if link else None
        resolved = canonicalize_request_url(urllib.parse.urljoin(self.app_url, href)) if href else self.url
        # Tapestry DirectLinks carrying session=T expire as soon as the scraper
        # closes its session and show "Session Timed Out" when clicked later.
        lower = resolved.lower()
        if "service=direct" in lower and "session=t" in lower:
            return canonicalize_request_url(self.latest_active_url), resolved
        return resolved, ""

    def _row_url(self, title_cell, row) -> str:
        public_url, _ = self._row_urls(title_cell, row)
        return public_url

    def _harvest_session_details(self, page, snapshots: list[str]) -> None:
        """Open same-session DirectLink HTML summary pages for matched rows (capped)."""
        max_details = int(self.config.get("max_detail_fetches", 10))
        if max_details <= 0 or not snapshots:
            return
        candidates: dict[str, str] = {}
        for snap in snapshots:
            for item in self.parse_listing(snap, self._active_keywords_lower):
                if not _is_actionable_closing(item.get("closing_date", "")):
                    continue
                tid = item.get("tender_id")
                s_url = (item.get("raw_data") or {}).get("session_url") or ""
                if tid and s_url and tid not in candidates:
                    candidates[tid] = s_url
                    if len(candidates) >= max_details:
                        break
            if len(candidates) >= max_details:
                break

        for tid, s_url in candidates.items():
            try:
                page.goto(canonicalize_request_url(s_url), timeout=15000, wait_until="domcontentloaded")
                page.wait_for_timeout(600)
                dhtml = page.content() or ""
                parsed = parse_gepnic_detail_html(dhtml)
                if parsed:
                    self._session_details[tid] = parsed
            except Exception as exc:
                logger.debug("[%s] detail fetch skipped for %s: %s", self.source_id, tid, exc)


def _clean_detail_label(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9%+₹ ]+", " ", (text or "").lower())
    return " ".join(cleaned.split())


def parse_gepnic_detail_html(html: str | None) -> dict[str, Any]:
    """Extract un-gated summary table fields from a GePNIC View Tender Details HTML page.

    Returns ``{}`` if the page is empty, a session-timeout page, or a CAPTCHA gate
    with no tender details table. Never interacts with document download links.
    """
    if not html:
        return {}
    low = html.lower()
    if "session has timed out" in low or "invalid session" in low:
        return {}

    soup = BeautifulSoup(html, "html.parser")
    pairs: dict[str, str] = {}
    for row in soup.find_all("tr"):
        cells = row.find_all(["td", "th"])
        for idx in range(0, len(cells) - 1):
            c_key = cells[idx]
            c_val = cells[idx + 1]
            k_classes = " ".join(c_key.get("class") or ()).lower()
            v_classes = " ".join(c_val.get("class") or ()).lower()
            is_caption_pair = ("caption" in k_classes and "field" in v_classes) or c_key.name == "th"
            raw_k = c_key.get_text(" ", strip=True)
            raw_v = c_val.get_text(" ", strip=True)
            if not raw_k or len(raw_k) > 80:
                continue
            if is_caption_pair or raw_k.endswith(":") or any(
                tok in raw_k.lower()
                for tok in (
                    "tender value", "emd amount", "emd exemption", "emd percentage",
                    "work description", "pre qualification", "pre bid meeting",
                    "location", "pincode", "tender fee", "product category",
                )
            ):
                norm_k = _clean_detail_label(raw_k)
                if norm_k and norm_k not in pairs and raw_v:
                    pairs[norm_k] = " ".join(raw_v.split())

    if not pairs:
        return {}

    out: dict[str, Any] = {"detail_fetched": True}

    def _find_val(*prefixes: str) -> str:
        for pref in prefixes:
            for k, v in pairs.items():
                if pref in k:
                    return v
        return ""

    # 1. Tender Value in ₹
    val_raw = _find_val("tender value")
    if val_raw and val_raw.upper() not in {"NA", "N/A", "NIL", "0", "0.00", "REFER TENDER DOCUMENTS"}:
        amt, _ = parse_amount_with_unit(val_raw)
        if amt is None:
            amt = _parse_inr_amount(val_raw)
        if amt is not None and amt >= 1000:
            out["est_value"] = float(amt)

    # 2. EMD Amount & EMD Exemption
    emd_ex_raw = _find_val("emd exemption")
    if emd_ex_raw:
        if re.search(r"\byes\b", emd_ex_raw, re.I):
            out["emd_exemption"] = "yes"
        elif re.search(r"\bno\b", emd_ex_raw, re.I):
            out["emd_exemption"] = "no"

    emd_raw = _find_val("emd amount")
    if emd_raw:
        if re.search(r"^(?:nil|none|na|n/a|0(?:\.0+)?)$", emd_raw.strip(), re.I):
            out["emd_amount"] = 0.0
            out["emd_verified"] = True
        else:
            amt, _ = parse_amount_with_unit(emd_raw)
            if amt is None:
                amt = _parse_inr_amount(emd_raw)
            if amt is not None and amt >= 0:
                out["emd_amount"] = float(amt)
                out["emd_verified"] = True

    emd_pct_raw = _find_val("emd percentage")
    if emd_pct_raw:
        m_pct = re.search(r"(\d+(?:\.\d+)?)", emd_pct_raw)
        if m_pct:
            out["emd_percentage"] = float(m_pct.group(1))

    # 3. Pre-Bid Meeting & Work Description & Location
    prebid_raw = _find_val("pre bid meeting date", "pre bid meeting")
    if prebid_raw:
        if re.search(r"\b(?:na|n/a|no|nil)\b", prebid_raw, re.I):
            out["pre_bid_required"] = "no"
        else:
            out["pre_bid_required"] = "yes"
            m_dt = re.search(r"\d{1,2}-[A-Za-z]{3}-\d{4}[^|]*", prebid_raw)
            if m_dt:
                out["pre_bid_date"] = m_dt.group(0).strip()

    work_desc = _find_val("work description")
    if work_desc and work_desc.upper() not in {"NA", "N/A", "AS PER NIT", "REFER NIT"}:
        out["work_description"] = work_desc[:600]

    pqc = _find_val("pre qualification", "nda pre qualification")
    if pqc and pqc.upper() not in {"NA", "N/A", "PLEASE REFER TENDER DOCUMENTS"}:
        out["pqc_summary"] = pqc[:400]

    loc = _find_val("location")
    pin = _find_val("pincode")
    if loc or pin:
        out["location"] = " ".join(p for p in (loc, pin) if p and p.upper() not in {"NA", "N/A"}).strip()

    prod_cat = _find_val("product category")
    if prod_cat and prod_cat.upper() not in {"NA", "N/A"}:
        out["product_category"] = prod_cat[:160]

    return out


def apply_gepnic_detail(item: dict[str, Any], detail: dict[str, Any]) -> None:
    """Merge parsed GePNIC HTML detail fields onto a normalized adapter tender dict."""
    if not detail:
        return
    if detail.get("est_value") and not item.get("est_value"):
        item["est_value"] = float(detail["est_value"])
    if "emd_amount" in detail:
        item["emd_amount"] = float(detail["emd_amount"])
    raw = item.setdefault("raw_data", {})
    for key in (
        "detail_fetched", "emd_verified", "emd_exemption", "emd_percentage",
        "pre_bid_required", "pre_bid_date", "work_description", "pqc_summary",
        "location", "product_category",
    ):
        if key in detail and detail[key] not in (None, ""):
            raw[key] = detail[key]
