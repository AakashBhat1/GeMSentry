"""GeM bidplus HTTP/Playwright client and card parsing."""

import datetime
import errno
import http.client
import json
import os
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from bs4 import BeautifulSoup

from gemsentry.constants import logger
from gemsentry.dateparse import parse_gem_date, parse_iso_date_to_gem
from gemsentry.search import build_search_plan, matches_search_result
from gemsentry.sources.attribution import normalize_host
from gemsentry.sources.http import build_verified_ssl_context
from gemsentry.textutils import _parse_inr_amount, today_iso

# Every GeM property (bidplus, mkp, ...) is a subdomain of this.
GEM_HOST = "gem.gov.in"

# Per-request ceiling for a raw-HTTP PDF fetch. A host that never completes
# the TCP handshake burns this whole budget, so it stays deliberately short;
# callers override it from download_policy.download_timeout.
DEFAULT_DOWNLOAD_TIMEOUT = 15

# GeM's Solr-backed all-bids-data endpoint is slow on popular phrases
# ("IOT ENERGY METER") and can hang with no body. Each page is bounded;
# the whole keyword job is bounded separately so pagination cannot stall.
DEFAULT_SEARCH_TIMEOUT = 20
DEFAULT_SEARCH_RETRIES = 1
DEFAULT_CONNECTION_ATTEMPTS = 3
DEFAULT_INTER_PAGE_JITTER = (0.2, 0.5)
DEFAULT_KEYWORD_DEADLINE = 60
DEFAULT_AUTO_SEARCH_DEADLINE = 300
MAX_SEARCH_PAGES = 1000


class SessionBlocked(RuntimeError):
    """GeM rejected the harvested session; search results are incomplete."""

    def __init__(self):
        super().__init__("GeM session blocked, results incomplete")


def search_deadline(max_pages):
    return DEFAULT_AUTO_SEARCH_DEADLINE if max_pages is None else DEFAULT_KEYWORD_DEADLINE


GEM_BIDPLUS = "https://bidplus.gem.gov.in"
GEM_ALL_BIDS_DATA = f"{GEM_BIDPLUS}/all-bids-data"

# Patch point for unit tests (supports both gem_client._urlopen = fake and mock.patch).
_ORIGINAL_URLOPEN = urllib.request.urlopen
_urlopen = _ORIGINAL_URLOPEN


def _current_urlopen():
    if _urlopen is not _ORIGINAL_URLOPEN:
        return _urlopen
    return urllib.request.urlopen

# Product-name hyphens (LEAD-ACID, NB-IOT, NI-CD, E-GOVERNANCE). GeM's query
# parser treats '-' as Lucene NOT, and all-bids-data then 404s.
_HYPHEN_AS_SEPARATOR = re.compile(r"(?<=[A-Za-z0-9])-(?=[A-Za-z0-9])")
_PDF_MAGIC = b"%PDF"


def normalize_search_keyword(keyword):
    """Turn a user keyword into a GeM full-text query string.

    Hyphens between alphanumerics are word separators in these product names,
    not Lucene operators. Spaces are collapsed. The result is safe to embed
    in the JSON ``searchBid`` field (the form body is then urlencoded).
    """
    text = " ".join(str(keyword or "").split())
    return _HYPHEN_AS_SEPARATOR.sub(" ", text).strip()


def gem_document_url(document_id):
    """Build ``showbidDocument`` URL without turning slashes into extra path segments.

    Bid numbers look like ``GEM/2026/B/7553726``. Interpolating that raw value
    produces ``/showbidDocument/GEM/2026/B/7553726``, which GeM routes as nested
    paths and 404s. Numeric Solr ids stay unquoted.
    """
    if document_id in (None, ""):
        return ""
    token = str(document_id).strip()
    if not token:
        return ""
    if re.fullmatch(r"\d+", token):
        encoded = token
    else:
        encoded = urllib.parse.quote(token, safe="")
    return f"{GEM_BIDPLUS}/showbidDocument/{encoded}"


def looks_like_pdf_url(url):
    """True when ``url`` is a document endpoint, not an HTML listing page.

    BHEL (and other table adapters) store the listing-row href as ``url``.
    That page is Drupal HTML; fetching it as a PDF corrupts the downloads
    tree. GeM bid documents live on bidplus ``showbidDocument`` /
    ``showradocumentPdf`` paths, or a ``.pdf`` link.
    """
    if not url:
        return False
    lower = str(url).strip().lower()
    if not lower.startswith("http://") and not lower.startswith("https://"):
        return False
    path = urllib.parse.urlparse(lower).path
    if path.endswith(".pdf"):
        return True
    if "showbiddocument" in path or "showradocument" in path or "viewdocumentpt" in path:
        return True
    return False


def classify_document_body(body, content_type=""):
    """Return ``pdf``, ``html``, or ``unknown`` from magic bytes then content-type.

    Login/error interstitials are often served with ``Content-Type: application/pdf``
    because the URL looks like a document. Magic bytes win; an HTML signature
    in the first 2 KiB still counts as HTML even when the header says PDF.
    """
    raw = body or b""
    stripped = raw.lstrip()
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    head = stripped[:2048].lower()

    if stripped.startswith(_PDF_MAGIC) or _PDF_MAGIC + b"-" in stripped[:1024]:
        if b"<html" in head or b"<!doctype html" in head:
            return "html"
        return "pdf"
    if (
        stripped.lower().startswith(b"<!doctype html")
        or stripped.lower().startswith(b"<html")
        or b"<html" in head
        or b"<!doctype html" in head
    ):
        return "html"
    if "html" in ctype or ctype == "text/html":
        return "html"
    if ctype == "application/pdf" or ctype.endswith("/pdf"):
        # Header claimed PDF but the body did not start with %PDF.
        return "unknown"
    return "unknown"


def is_pdf_file(path):
    """True when ``path`` exists and begins with PDF magic bytes."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(2048)
    except OSError:
        return False
    return classify_document_body(head) == "pdf"


def build_search_payload(keyword, page_num=1, sort_order="Bid-Start-Date-Latest"):
    """JSON object GeM expects inside the ``payload`` form field."""
    param = {
        "searchBid": normalize_search_keyword(keyword),
        "searchType": "fullText",
    }
    payload = {
        "param": param,
        "filter": {
            "bidStatusType": "ongoing_bids",
            "byType": "all",
            "highBidValue": "",
            "byEndDate": {"from": "", "to": ""},
            "sort": sort_order,
        },
    }
    # GeM's loadBids() posts page beside param/filter. Nesting it inside
    # param is silently ignored and returns page 1 over and over.
    if page_num > 1:
        payload["page"] = page_num
    return payload


def encode_search_form(payload_dict, csrf_token=""):
    """URL-encode the GeM search form.

    Compact JSON avoids ``+`` (from ``quote_plus``) replacing the spaces that
    ``json.dumps`` would otherwise insert around ``:`` and ``,``. ``quote``
    (percent-encoding, including spaces as ``%20``) is used so a server that
    does not treat ``+`` as space cannot corrupt the JSON.
    """
    payload = json.dumps(payload_dict, separators=(",", ":"), ensure_ascii=True)
    return urllib.parse.urlencode(
        {"payload": payload, "csrf_bd_gem_nk": csrf_token or ""},
        quote_via=urllib.parse.quote,
    ).encode("utf-8")


def search_request_url():
    """GeM listing search is a POST to this URL; the keyword is never a path segment."""
    return GEM_ALL_BIDS_DATA


class KeywordSearchTimeout(TimeoutError):
    """Raised when a keyword search exceeds its per-request or wall-clock budget."""


def _save_pdf_body(body, save_path, content_type="", source=""):
    kind = classify_document_body(body, content_type)
    if kind != "pdf":
        logger.warning(
            "Refusing to save %s body as PDF (%s, %d bytes, Content-Type: %s).",
            kind, source or save_path, len(body or b""), content_type or "n/a",
        )
        return False
    os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)
    with open(save_path, "wb") as handle:
        handle.write(body)
    return True


def parse_cards(html, keyword):
    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one("#bidCard") or soup
    cards = container.select("div.card")
    results = []

    for card in cards:
        try:
            bid_link = card.select_one("p.bid_no a.bid_no_hover, p.bid_no a, a.bid_no_hover")
            if not bid_link:
                continue
            bid_no = bid_link.get_text(strip=True)
            if not bid_no or len(bid_no) < 5:
                continue

            pdf_href = bid_link.get("href", "")
            if pdf_href.startswith("http"):
                pdf_url = pdf_href
            elif pdf_href:
                pdf_url = urllib.parse.urljoin("https://bidplus.gem.gov.in/all-bids", pdf_href)
            else:
                pdf_url = gem_document_url(bid_no)

            title = ""
            col4 = card.select_one("div.col-md-4")
            if col4:
                popover = col4.select_one("a[data-toggle='popover']")
                if popover:
                    title = popover.get("data-content") or popover.get("title") or popover.get_text(strip=True)
                else:
                    rows = col4.select("div.row")
                    if rows:
                        title = rows[0].get_text(strip=True).replace("Items:", "").strip()

            if not title:
                continue

            quantity = "N/A"
            est_value_inr = None
            if col4:
                rows = col4.select("div.row")
                for r in rows:
                    txt = r.get_text(" ", strip=True)
                    if "Quantity:" in txt or "Quantity" in txt:
                        quantity = re.sub(r'(?i)Quantity\s*:', "", txt).strip()
                    # BE-16: estimated / contract / bid value on the card
                    if est_value_inr is None and re.search(
                        r'(?i)(?:Estimated\s*(?:Value|Bid\s*Value)|Bid\s*Value|Contract\s*Value|Value\s*:)',
                        txt
                    ):
                        value_text = re.split(
                            r'(?i)(?:Estimated\s*(?:Bid\s*)?Value|Bid\s*Value|Contract\s*Value|Value\s*:)',
                            txt, maxsplit=1,
                        )[-1].lstrip(" :")
                        amt = _parse_inr_amount(value_text)
                        if amt is not None and amt >= 1000:
                            est_value_inr = amt

            # Also scan whole card text for value labels if not found in col4 rows
            if est_value_inr is None:
                card_text = card.get_text(" ", strip=True)
                vm = re.search(
                    r'(?i)(?:Estimated\s*(?:Bid\s*)?Value|Bid\s*Value|Contract\s*Value)\s*:?\s*'
                    r'(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)',
                    card_text
                )
                if vm:
                    amt = _parse_inr_amount(vm.group(1))
                    if amt is not None and amt >= 1000:
                        est_value_inr = amt

            department = "N/A"
            col5 = card.select_one("div.col-md-5")
            if col5:
                rows = col5.select("div.row")
                if len(rows) >= 2:
                    department = rows[1].get_text(separator=" | ", strip=True).replace("Department Name And Address:", "").strip()
                elif rows:
                    department = rows[0].get_text(separator=" | ", strip=True).replace("Department Name And Address:", "").strip()

            department = re.sub(r'\s+', ' ', department)

            start_date_el = card.select_one(".start_date")
            start_date = start_date_el.get_text(strip=True) if start_date_el else "N/A"

            end_date_el = card.select_one(".end_date, span.end_date")
            end_date = end_date_el.get_text(strip=True) if end_date_el else "N/A"

            results.append({
                "bid_no": bid_no,
                "title": title,
                "primary_item": title.split(",", 1)[0].strip(),
                "item_category": title,
                "quantity": quantity,
                "department": department,
                "est_value_inr": est_value_inr,
                "start_date": start_date,
                "end_date": end_date,
                "pdf_url": pdf_url,
                "source_id": "gem",
                "source_name": "Government e-Marketplace (GeM)",
                "keyword": keyword,
                "downloaded": False,
                "local_pdf_path": "",
                "first_seen": today_iso(),
                "status": "Pending Review",
                "analysis": None
            })
        except Exception as e:
            logger.error(f"Error parsing card: {e}")
            continue

    return results


def select_sort_order(page, sort_order="Bid-Start-Date-Latest"):
    sort_map = {
        "Bid-Start-Date-Latest": ("Bid Start Date: Latest First", "#Bid-Start-Date-Latest"),
        "Bid-Start-Date-Oldest": ("Bid Start Date: Oldest First", "#Bid-Start-Date-Oldest"),
        "Bid-End-Date-Latest": ("Bid End Date: Latest First", "#Bid-End-Date-Latest"),
        "Bid-End-Date-Oldest": ("Bid End Date: Oldest First", "#Bid-End-Date-Oldest")
    }

    label, selector_id = sort_map.get(sort_order, ("Bid Start Date: Latest First", "#Bid-Start-Date-Latest"))
    logger.info(f"Setting sorting to '{label}'...")
    try:
        sort_button = page.locator("#currentSort")
        if sort_button.count() > 0:
            sort_button.click()
            page.wait_for_timeout(800)

            option = page.locator(selector_id)
            if option.count() > 0:
                option.click()
                page.wait_for_timeout(3000)  # Wait for AJAX refresh
                logger.info(f"Successfully set sort order to '{label}'")
                return True
        logger.warning(f"Could not find the sort button (#currentSort) or target option ({selector_id}) on the page.")
    except Exception as e:
        logger.error(f"Failed to set sorting option: {e}")
    return False


def is_gem_url(url):
    """True when ``url`` points at GeM itself (bid documents live on a subdomain).

    Suffix matching is anchored on a dot so a lookalike host such as
    ``notgem.gov.in`` cannot pass as GeM.
    """
    host = normalize_host(url)
    return host == GEM_HOST or host.endswith("." + GEM_HOST)


def download_pdf_http(pdf_url, save_path, cookie_header,
                      referer="https://bidplus.gem.gov.in/all-bids",
                      timeout=DEFAULT_DOWNLOAD_TIMEOUT,
                      retries=1):
    """
    Fast raw-HTTP PDF download using the harvested browser session cookies
    (BE-27) — ~0.3–1s vs 2–4s for a full Playwright page. Thread-safe.
    Returns True only when the body is a real PDF; callers fall back to
    download_rfp_pdf (browser) on False. HTML interstitials (login, error
    pages, BHEL listing pages) are never written to ``save_path``.

    The session cookie is only ever sent to GeM. A tender record can carry any
    portal's document URL, and the bidplus session token must not travel to a
    third-party host just because the record ended up in this code path.
    """
    if not pdf_url:
        return False
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/pdf,application/octet-stream,*/*",
        "Referer": referer,
    }
    if cookie_header:
        if is_gem_url(pdf_url):
            headers["Cookie"] = cookie_header
        else:
            logger.debug("Withholding GeM session cookie from non-GeM host: %s", pdf_url)
    attempts = 1 + max(0, int(retries))
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(pdf_url, headers=headers)
            with _current_urlopen()(req, context=_SSL_CTX, timeout=timeout) as resp:
                body = resp.read()
                content_type = resp.headers.get("Content-Type", "") if getattr(resp, "headers", None) else ""
            return _save_pdf_body(body, save_path, content_type, source=pdf_url)
        except Exception as e:
            if attempt < attempts and (
                _is_timeout(e) or _is_transient_http_error(e) or _is_transient_connection_error(e)
            ):
                time.sleep(random.uniform(0.3, 0.7))
                continue
            logger.debug("HTTP download failed for %s: %s", pdf_url, e)
            break
    return False


def download_rfp_pdf(context, pdf_url, save_path):
    page = None
    try:
        page = context.new_page()
        download_container = []
        page.on("download", lambda d: download_container.append(d))

        response = None
        try:
            response = page.goto(pdf_url, wait_until="commit", timeout=15000)
        except Exception as e:
            if "download" in str(e).lower() or "navigated to a download" in str(e).lower():
                response = None
            else:
                raise e

        # Give up to 1s for download object event to register if committed
        if not download_container and not response:
            page.wait_for_timeout(500)

        # Scenario A: Download event triggered. Playwright will write whatever
        # the server streamed -- including HTML interstitials -- so the file
        # is classified after save and discarded when it is not a PDF.
        if download_container:
            download = download_container[0]
            os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)
            download.save_as(save_path)
            try:
                with open(save_path, "rb") as handle:
                    body = handle.read()
            except OSError:
                return False
            suggested_type = ""
            try:
                suggested_type = download.suggested_filename or ""
            except Exception:
                suggested_type = ""
            if classify_document_body(body, suggested_type) == "pdf":
                logger.info(f"Successfully saved PDF via download event: {os.path.basename(save_path)}")
                return True
            logger.warning(
                "Download event for %s was not a PDF; removing %s.",
                pdf_url, os.path.basename(save_path),
            )
            try:
                os.remove(save_path)
            except OSError:
                pass
            return False

        # Scenario B: Loaded inline. Do not trust Content-Type alone -- GeM
        # login/error pages are frequently labelled application/pdf.
        if response and response.status == 200:
            body = response.body()
            content_type = (response.headers or {}).get("content-type", "")
            if _save_pdf_body(body, save_path, content_type, source=pdf_url):
                logger.info(f"Successfully saved PDF via response body: {os.path.basename(save_path)}")
                return True
            logger.warning(
                "Response was not a PDF (Content-Type: %s).",
                content_type or "n/a",
            )

    except Exception as e:
        logger.error(f"Download failed for {pdf_url}: {e}")
    finally:
        if page:
            try:
                page.close()
            except Exception:
                pass
    return False


def _first_doc_value(doc, *keys, default=None):
    """Return the first non-empty scalar from a Solr field's list/scalar shapes."""
    for key in keys:
        value = doc.get(key)
        if isinstance(value, (list, tuple)):
            value = next((item for item in value if item not in (None, "")), None)
        if value not in (None, ""):
            return value
    return default


def _doc_bool(doc, *keys):
    value = _first_doc_value(doc, *keys)
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "y"}
    return bool(value)


def _doc_estimated_value(doc):
    """Accept value fields seen across old/new GeM response variants."""
    value = _first_doc_value(
        doc,
        "b_estimated_value",
        "b_estimated_bid_value",
        "estimated_bid_value",
        "b_total_value",
        "b_bid_value",
    )
    amount = _parse_inr_amount(value) if value not in (None, "") else None
    return amount if amount is not None and amount >= 1000 else None


def doc_to_tender(doc, keyword):
    """Normalize one current GeM/Solr listing document into a scored record."""
    result_bid_no = str(_first_doc_value(doc, "b_bid_number", default="N/A"))
    parent_bid_no = str(_first_doc_value(doc, "b_bid_number_parent", default=""))
    is_reverse_auction = "/R/" in result_bid_no.upper() and bool(parent_bid_no)
    bid_no = parent_bid_no if is_reverse_auction else result_bid_no

    result_id = _first_doc_value(doc, "id", "b_id")
    parent_id = _first_doc_value(doc, "b_id_parent")
    document_id = parent_id if is_reverse_auction and parent_id is not None else result_id

    summary_category = str(_first_doc_value(
        doc, "b_category_name", "bd_category_name", default=""
    )).strip()
    item_category = str(_first_doc_value(
        doc, "bd_category_name", "b_category_name", default=summary_category
    )).strip()
    title = summary_category or item_category or "N/A"
    boq_title = str(_first_doc_value(doc, "bbt_title", default="")).strip()
    if boq_title and boq_title.casefold() not in title.casefold():
        title = f"{title} - {boq_title}"
    primary_item = (item_category or title).split(",", 1)[0].strip()

    quantity = str(_first_doc_value(doc, "b_total_quantity", default="N/A"))
    dept_min = str(_first_doc_value(doc, "ba_official_details_minName", default="")).strip()
    dept_name = str(_first_doc_value(doc, "ba_official_details_deptName", default="")).strip()
    department = " | ".join(filter(None, [dept_min, dept_name])) or "N/A"
    start_iso = _first_doc_value(doc, "final_start_date_sort", default="")
    end_iso = _first_doc_value(doc, "final_end_date_sort", default="")
    start_date = parse_iso_date_to_gem(str(start_iso))
    end_date = parse_iso_date_to_gem(str(end_iso))

    pdf_url = gem_document_url(document_id)
    return {
        "bid_no": bid_no,
        "gem_result_bid_no": result_bid_no,
        "gem_parent_bid_no": parent_bid_no or None,
        "gem_document_id": str(document_id) if document_id not in (None, "") else None,
        "title": title,
        "primary_item": primary_item,
        "item_category": item_category,
        "quantity": quantity,
        "department": department,
        "est_value_inr": _doc_estimated_value(doc),
        "start_date": start_date,
        "end_date": end_date,
        "pdf_url": pdf_url,
        "is_reverse_auction": is_reverse_auction,
        "is_custom_bid": _doc_bool(doc, "b_is_custom_item"),
        "is_boq": _doc_bool(doc, "bd_details_is_boq", "bd_details_new_boq"),
        "is_global_tendering": _doc_bool(doc, "ba_is_global_tendering"),
        "is_single_packet": _doc_bool(doc, "ba_is_single_packet"),
        "is_high_value": _doc_bool(doc, "is_high_value"),
        "gem_bid_type": _first_doc_value(doc, "b_bid_type", "b_type"),
        "gem_status": _first_doc_value(doc, "b_status", "ra_b_status"),
        # Stamped so the marketplace is one portal among many in the dashboard
        # filter, rather than the unlabelled default everything else is not.
        "source_id": "gem",
        "source_name": "Government e-Marketplace (GeM)",
        "keyword": keyword,
        "downloaded": False,
        "local_pdf_path": "",
        "first_seen": today_iso(),
        "status": "Pending Review",
        "analysis": None
    }


# bidplus.gem.gov.in serves a valid public chain, so verification stays on:
# an unverified context would let anyone on the network rewrite bid data.
_SSL_CTX = build_verified_ssl_context()


def _iter_exception_chain(exc):
    """Yield ``exc`` and any wrapped reason/cause/context without cycling."""
    queue = [exc]
    seen = set()
    while queue:
        cur = queue.pop(0)
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        yield cur
        if isinstance(cur, BaseException):
            reason = getattr(cur, "reason", None)
            if isinstance(reason, BaseException):
                queue.append(reason)
            if cur.__cause__ is not None:
                queue.append(cur.__cause__)
            if cur.__context__ is not None:
                queue.append(cur.__context__)


def _is_timeout(exc):
    for item in _iter_exception_chain(exc):
        if isinstance(item, (TimeoutError, socket.timeout, KeywordSearchTimeout)):
            return True
        if isinstance(item, urllib.error.URLError):
            reason = getattr(item, "reason", None)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                return True
        if "timed out" in str(item).lower():
            return True
    return False


def _is_transient_http_error(exc):
    return isinstance(exc, urllib.error.HTTPError) and exc.code in {408, 429, 500, 502, 503, 504}


_TRANSIENT_CONN_ERRNOS = {
    errno.ECONNRESET,
    errno.ECONNABORTED,
    errno.EPIPE,
    10053,  # WSAECONNABORTED on Windows
    10054,  # WSAECONNRESET on Windows
}
_TRANSIENT_CONN_PHRASES = (
    "remote end closed connection",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "eof occurred in violation of protocol",
    "unexpected_eof_while_reading",
)


def _is_transient_connection_error(exc):
    """True for socket resets, RemoteDisconnected, BrokenPipe, and transient SSL EOFs."""
    chain = list(_iter_exception_chain(exc))
    if any(isinstance(item, ssl.SSLCertVerificationError) for item in chain):
        return False
    for item in chain:
        if isinstance(
            item,
            (
                http.client.RemoteDisconnected,
                http.client.IncompleteRead,
                ConnectionError,
                EOFError,
                ssl.SSLEOFError,
            ),
        ):
            return True
        if isinstance(item, ssl.SSLError):
            low = str(item).lower()
            if any(tok in low for tok in ("eof", "reset", "broken pipe", "aborted", "closed")):
                return True
        if isinstance(item, OSError) and getattr(item, "errno", None) in _TRANSIENT_CONN_ERRNOS:
            return True
        reason = getattr(item, "reason", None) if isinstance(item, urllib.error.URLError) else None
        text = f"{item} {reason or ''}".lower()
        if any(phrase in text for phrase in _TRANSIENT_CONN_PHRASES):
            return True
    return False


def classify_query_error(exc) -> str:
    """Short diagnostic label for warnings and failure summaries."""
    if exc is None:
        return "unknown error"
    if isinstance(exc, SessionBlocked):
        return "SessionBlocked"
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 403:
            return "SessionBlocked"
        return f"HTTP {exc.code}"
    chain = list(_iter_exception_chain(exc))
    for item in chain:
        if isinstance(item, http.client.RemoteDisconnected):
            return "RemoteDisconnected"
    for item in chain:
        if isinstance(item, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ssl.SSLEOFError)):
            return type(item).__name__
    if _is_transient_connection_error(exc):
        return "connection error"
    if _is_timeout(exc):
        return "timeout"
    return type(exc).__name__


class GemRateLimiter:
    """Shared rate-limit cooldown across concurrent GeM search workers."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cooldown_until = 0.0
        self._epoch = 0
        self.rate_limit_hits = 0

    def record_429(self, retry_after: float | None = None) -> tuple[int, float]:
        base_window = 4.0 + random.uniform(0.0, 4.0)
        jitter = random.uniform(0.25, 1.0)
        wait_s = max(float(retry_after or 0.0), base_window) + jitter
        now_mono = time.monotonic()
        with self._lock:
            self._epoch += 1
            self.rate_limit_hits += 1
            target = now_mono + wait_s
            if target > self._cooldown_until:
                self._cooldown_until = target
            return self._epoch, max(0.0, self._cooldown_until - now_mono)

    def wait_if_needed(self, max_wait: float | None = None, skip_epoch: int | None = None) -> float:
        with self._lock:
            if skip_epoch is not None and self._epoch == skip_epoch:
                return 0.0
            delay = self._cooldown_until - time.monotonic()
        if delay <= 0:
            return 0.0
        delay += random.uniform(0.05, 0.35)
        if max_wait is not None:
            delay = min(delay, max(0.0, max_wait))
        if delay > 0:
            time.sleep(delay)
        return delay


class _CachedQueryEntry:
    def __init__(self):
        self.done = threading.Event()
        self.cards: list[dict] = []
        self.scanned: int = 0
        self.outside_dates: int = 0
        self.error: Exception | None = None
        self.failed_page: int | None = None
        self.page_limit_reached: bool = False


class GemQueryCache:
    """Per-run singleflight cache of raw GeM search results keyed by query parameters."""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[tuple, _CachedQueryEntry] = {}
        self.cache_hits = 0
        self.unique_fetches = 0

    def get_or_fetch(self, key: tuple, fetch_fn, wait_timeout: float | None = None) -> tuple[_CachedQueryEntry, bool]:
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                self.cache_hits += 1
                is_owner = False
            else:
                existing = _CachedQueryEntry()
                self._entries[key] = existing
                self.unique_fetches += 1
                is_owner = True

        if not is_owner:
            existing.done.wait(timeout=wait_timeout)
            return existing, True

        try:
            fetch_fn(existing)
        except Exception as exc:
            existing.error = exc
            raise
        finally:
            existing.done.set()
        return existing, False

    def invalidate_failed(self) -> int:
        """Drop failed entries (excluding HTTP 404 zero-hit aliases) before session retry."""
        removed = 0
        with self._lock:
            for key in list(self._entries):
                entry = self._entries[key]
                if not entry.done.is_set() or entry.error is None:
                    continue
                if isinstance(entry.error, urllib.error.HTTPError) and entry.error.code == 404:
                    continue
                del self._entries[key]
                removed += 1
        return removed

    def summary(self) -> dict:
        """Aggregate unique query outcomes recorded in this cache."""
        with self._lock:
            entries = [e for e in self._entries.values() if e.done.is_set()]
        succeeded = 0
        failed = 0
        page1_failed = 0
        scanned = 0
        errors: list[str] = []
        for entry in entries:
            scanned += entry.scanned
            if entry.error is None or (
                isinstance(entry.error, urllib.error.HTTPError) and entry.error.code == 404
            ):
                succeeded += 1
            else:
                failed += 1
                if entry.failed_page == 1:
                    page1_failed += 1
                errors.append(classify_query_error(entry.error))
        return {
            "unique_queries_total": len(entries),
            "unique_queries_succeeded": succeeded,
            "unique_queries_failed": failed,
            "unique_page1_failed": page1_failed,
            "cache_hits": self.cache_hits,
            "listings_scanned": scanned,
            "error_types": errors,
        }


def _retry_after(exc):
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 429:
        return None
    value = exc.headers.get("Retry-After") if exc.headers else None
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            return max(0.0, (parsedate_to_datetime(value) - datetime.datetime.now(datetime.UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def _post_search_page(keyword, cookie_header, csrf_token, page_num, sort_order,
                      timeout=DEFAULT_SEARCH_TIMEOUT):
    """POST one all-bids-data page. Raises on HTTP/network failure."""
    payload_dict = build_search_payload(keyword, page_num=page_num, sort_order=sort_order)
    data = encode_search_form(payload_dict, csrf_token)
    req = urllib.request.Request(
        search_request_url(),
        data=data,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://bidplus.gem.gov.in/all-bids",
            "Cookie": cookie_header or "",
        },
        method="POST",
    )
    with _current_urlopen()(req, context=_SSL_CTX, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        try:
            result = json.loads(body)
        except ValueError as exc:
            raise SessionBlocked() from exc
        if not isinstance(result, dict) or "response" not in result:
            raise SessionBlocked()
        return result


def _fetch_page_with_retries(
    keyword,
    query,
    cookie_header,
    csrf_token,
    page_num,
    sort_order,
    timeout,
    retries,
    started,
    deadline,
    stop_event=None,
    rate_limiter: GemRateLimiter | None = None,
):
    """Fetch a single search page with transient HTTP/connection retries and 429 cooldown."""
    if stop_event is not None and stop_event.is_set():
        raise SessionBlocked()

    remaining = deadline - (time.monotonic() - started)
    if remaining <= 0:
        logger.error(
            "Keyword '%s' hit the %ss wall-clock deadline on page %d; failing fast.",
            keyword, deadline, page_num,
        )
        return None, KeywordSearchTimeout("keyword deadline reached"), 0, 0

    if page_num > 1:
        jitter = min(random.uniform(*DEFAULT_INTER_PAGE_JITTER), max(0.0, remaining))
        if jitter > 0:
            time.sleep(jitter)

    max_attempts = 1 + max(0, int(retries))
    attempt = 1
    last_error = None
    page_timeout = min(timeout, max(0.0, deadline - (time.monotonic() - started)))
    waited_epoch = None

    while attempt <= max_attempts:
        if stop_event is not None and stop_event.is_set():
            raise SessionBlocked()
        remaining = deadline - (time.monotonic() - started)
        if remaining <= 0:
            last_error = KeywordSearchTimeout("keyword deadline reached")
            break
        if rate_limiter is not None:
            rate_limiter.wait_if_needed(max_wait=remaining, skip_epoch=waited_epoch)
            remaining = deadline - (time.monotonic() - started)
            if remaining <= 0:
                last_error = KeywordSearchTimeout("keyword deadline reached")
                break

        page_timeout = min(timeout, remaining)
        try:
            res_json = _post_search_page(
                query, cookie_header, csrf_token, page_num, sort_order,
                timeout=page_timeout,
            )
            if not isinstance(res_json, dict) or "response" not in res_json:
                raise SessionBlocked()
            return res_json, None, attempt, page_timeout
        except Exception as exc:
            if (
                isinstance(exc, SessionBlocked)
                or (isinstance(exc, urllib.error.HTTPError) and exc.code == 403)
            ):
                if stop_event is not None:
                    stop_event.set()
                raise SessionBlocked() from exc

            last_error = exc
            is_conn_err = _is_transient_connection_error(exc)
            if is_conn_err and int(retries) > 0:
                max_attempts = max(max_attempts, DEFAULT_CONNECTION_ATTEMPTS)

            is_retryable = _is_timeout(exc) or _is_transient_http_error(exc) or is_conn_err
            if is_retryable and attempt < max_attempts:
                retry_after = _retry_after(exc)
                is_429 = isinstance(exc, urllib.error.HTTPError) and exc.code == 429
                if is_429:
                    if rate_limiter is not None:
                        waited_epoch, _ = rate_limiter.record_429(retry_after=retry_after)
                    if retry_after is not None:
                        raw_backoff = max(2 ** (attempt - 1) + random.uniform(0, 0.25), retry_after)
                    else:
                        raw_backoff = 4.0 * (2 ** (attempt - 1)) + random.uniform(0.5, 2.0)
                elif is_conn_err:
                    raw_backoff = (2 ** attempt - 0.5) + random.uniform(0.0, 0.5)
                else:
                    raw_backoff = 2 ** (attempt - 1) + random.uniform(0, 0.25)

                backoff = min(raw_backoff, max(0.0, deadline - (time.monotonic() - started)))
                logger.warning(
                    "Keyword '%s' (query '%s') page %d temporarily failed (attempt %d/%d, %ss); retrying in %.1fs.",
                    keyword, query, page_num, attempt, max_attempts, page_timeout, backoff,
                )
                if backoff > 0:
                    time.sleep(backoff)
                attempt += 1
                continue
            break

    return None, last_error, max_attempts, page_timeout


def _populate_raw_query_entry(
    entry: _CachedQueryEntry,
    *,
    keyword: str,
    query: str,
    cookie_header: str,
    csrf_token: str | None,
    safety_max_pages: int,
    sort_order: str,
    min_days_left,
    max_days_left,
    timeout: float,
    retries: int,
    started: float,
    deadline: float,
    now: datetime.datetime,
    stop_event=None,
    rate_limiter: GemRateLimiter | None = None,
):
    """Fetch all pages of a unique GeM sub-query once and store date-filtered cards."""
    seen_documents: set[str] = set()
    for page_num in range(1, safety_max_pages + 1):
        res_json, page_err, attempts_used, page_timeout = _fetch_page_with_retries(
            keyword,
            query,
            cookie_header,
            csrf_token,
            page_num,
            sort_order,
            timeout,
            retries,
            started,
            deadline,
            stop_event=stop_event,
            rate_limiter=rate_limiter,
        )
        if page_err is not None:
            entry.error = page_err
            entry.failed_page = page_num
            if not (isinstance(page_err, urllib.error.HTTPError) and page_err.code == 404):
                if _is_timeout(page_err):
                    logger.error(
                        "Keyword '%s' (query '%s') page %d timed out after %s attempt(s) "
                        "(%ss each). Failing fast: %s",
                        keyword, query, page_num, attempts_used or 1, page_timeout, page_err,
                    )
                else:
                    logger.warning(
                        "API request failed for keyword '%s' (query '%s') page %d: %s",
                        keyword, query, page_num, page_err,
                    )
            break

        docs = (
            (res_json or {})
            .get("response", {})
            .get("response", {})
            .get("docs", [])
        )
        if not docs:
            break
        document_keys = {
            str(_first_doc_value(doc, "id", "b_id", "b_bid_number", default=json.dumps(doc, sort_keys=True)))
            for doc in docs
        }
        if document_keys <= seen_documents:
            logger.warning("Search incomplete for query '%s': GeM repeated results on page %d.", query, page_num)
            break
        seen_documents.update(document_keys)
        entry.scanned += len(docs)

        for doc in docs:
            t = doc_to_tender(doc, "")
            bid_no = t.get("bid_no")
            if not bid_no:
                continue
            if min_days_left is not None or max_days_left is not None:
                end_dt = parse_gem_date(t.get("end_date"))
                if not end_dt:
                    entry.outside_dates += 1
                    continue
                rem_days = (end_dt - now).total_seconds() / 86400.0
                min_d = float(min_days_left) if min_days_left is not None else 0.0
                max_d = float(max_days_left) if max_days_left is not None else 9999.0
                if not (min_d <= rem_days <= max_d):
                    entry.outside_dates += 1
                    continue
            entry.cards.append(t)

        total_found = (res_json or {}).get("response", {}).get("response", {}).get("numFound")
        if total_found is not None:
            try:
                if entry.scanned >= int(total_found):
                    break
            except (ValueError, TypeError):
                pass
    else:
        entry.page_limit_reached = True
        logger.warning(
            "Search incomplete for query '%s': page limit %d reached; more results may exist.",
            query, safety_max_pages,
        )


def fetch_keyword_bids_api(
    keyword,
    cookie_header,
    csrf_token,
    max_pages=None,
    sort_order="Bid-Start-Date-Latest",
    target_count=None,
    min_days_left=None,
    max_days_left=None,
    timeout=DEFAULT_SEARCH_TIMEOUT,
    retries=DEFAULT_SEARCH_RETRIES,
    deadline=None,
    stop_event=None,
    query_cache: GemQueryCache | None = None,
    rate_limiter: GemRateLimiter | None = None,
    telemetry: dict | None = None,
    profile: dict | None = None,
):
    tenders = []
    seen_bid_nos = set()
    safety_max_pages = MAX_SEARCH_PAGES if max_pages is None else max_pages
    if not isinstance(safety_max_pages, int) or not 1 <= safety_max_pages <= MAX_SEARCH_PAGES:
        raise ValueError("max_pages must be None or an integer between 1 and 1000")
    deadline = search_deadline(max_pages) if deadline is None else deadline
    matching_target_count = 0
    now = datetime.datetime.now()
    started = time.monotonic()
    plan = build_search_plan(keyword, profile=profile) if profile is not None else build_search_plan(keyword)

    if telemetry is not None:
        telemetry.update({
            "keyword": keyword,
            "queries_total": 0,
            "queries_succeeded": 0,
            "queries_failed": 0,
            "page1_failures": 0,
            "connection_failures": 0,
            "listings_scanned": 0,
            "cache_hits": 0,
            "error_types": [],
        })

    if len(plan.queries) > 1:
        logger.info(
            "Keyword '%s' expanded to %d focused portal queries: %s",
            keyword, len(plan.queries), ", ".join(plan.queries),
        )

    for query_idx, search_query in enumerate(plan.queries):
        if stop_event is not None and stop_event.is_set():
            raise SessionBlocked()
        if target_count and matching_target_count >= target_count:
            break
        if deadline - (time.monotonic() - started) <= 0:
            logger.warning("Search incomplete for '%s': %ss deadline reached before all queries finished.", keyword, deadline)
            if telemetry is not None and telemetry["queries_total"] == 0:
                telemetry["queries_total"] += 1
                telemetry["queries_failed"] += 1
                telemetry["page1_failures"] += 1
                telemetry["error_types"].append("timeout")
            break
        query = normalize_search_keyword(search_query)
        if query != (search_query or "").strip():
            logger.info("Query '%s' normalised to GeM query '%s'", search_query, query)

        if telemetry is not None:
            telemetry["queries_total"] += 1

        # Deduplicate raw GeM query execution across concepts within a run when
        # target_count is not constraining per-concept pagination.
        if query_cache is not None and target_count is None:
            cache_key = (
                query.casefold(),
                sort_order,
                safety_max_pages,
                min_days_left,
                max_days_left,
            )
            wait_budget = max(1.0, deadline - (time.monotonic() - started))
            entry, was_cached = query_cache.get_or_fetch(
                cache_key,
                lambda ent, _q=query: _populate_raw_query_entry(
                    ent,
                    keyword=keyword,
                    query=_q,
                    cookie_header=cookie_header,
                    csrf_token=csrf_token,
                    safety_max_pages=safety_max_pages,
                    sort_order=sort_order,
                    min_days_left=min_days_left,
                    max_days_left=max_days_left,
                    timeout=timeout,
                    retries=retries,
                    started=started,
                    deadline=deadline,
                    now=now,
                    stop_event=stop_event,
                    rate_limiter=rate_limiter,
                ),
                wait_timeout=wait_budget,
            )
            if isinstance(entry.error, SessionBlocked):
                raise entry.error

            if was_cached and telemetry is not None:
                telemetry["cache_hits"] += 1

            last_error = entry.error
            failed_page = entry.failed_page
            if last_error is not None:
                if (
                    query_idx > 0
                    and isinstance(last_error, urllib.error.HTTPError)
                    and last_error.code == 404
                ):
                    logger.debug(
                        "Secondary query '%s' (keyword '%s') page %s returned HTTP 404 (0 results).",
                        query, keyword, failed_page or 1,
                    )
                    last_error = None
                elif query_idx == 0 and isinstance(last_error, urllib.error.HTTPError) and last_error.code == 404:
                    logger.warning(
                        "API request failed for keyword '%s' (query '%s') page %s: %s",
                        keyword, query, failed_page or 1, last_error,
                    )

            excluded = 0
            for raw_card in entry.cards:
                bid_no = raw_card.get("bid_no")
                if not bid_no or bid_no in seen_bid_nos:
                    continue
                t = {**raw_card, "keyword": plan.canonical_keyword}
                if not matches_search_result(t, plan):
                    excluded += 1
                    continue
                seen_bid_nos.add(bid_no)
                tenders.append(t)
                matching_target_count += 1

            if telemetry is not None:
                telemetry["listings_scanned"] += entry.scanned
                if last_error is None:
                    telemetry["queries_succeeded"] += 1
                else:
                    telemetry["queries_failed"] += 1
                    if failed_page == 1:
                        telemetry["page1_failures"] += 1
                    if _is_transient_connection_error(last_error):
                        telemetry["connection_failures"] += 1
                    telemetry["error_types"].append(classify_query_error(last_error))

            logger.info(
                "Query '%s'%s: scanned %d listings; %d unrelated, %d outside date window; %d unique matches so far.",
                query,
                " (cached)" if was_cached else "",
                entry.scanned,
                excluded,
                entry.outside_dates,
                len(tenders),
            )

            if last_error is not None and not _is_transient_http_error(last_error):
                break
            continue

        # Uncached path (direct call without query_cache, or target_count goal mode).
        last_error = None
        failed_page = None
        seen_documents = set()
        scanned = 0
        excluded = 0
        outside_dates = 0
        for page_num in range(1, safety_max_pages + 1):
            res_json, page_err, attempts_used, page_timeout = _fetch_page_with_retries(
                keyword,
                query,
                cookie_header,
                csrf_token,
                page_num,
                sort_order,
                timeout,
                retries,
                started,
                deadline,
                stop_event=stop_event,
                rate_limiter=rate_limiter,
            )
            if page_err is not None:
                last_error = page_err
                failed_page = page_num
                if (
                    query_idx > 0
                    and isinstance(last_error, urllib.error.HTTPError)
                    and last_error.code == 404
                ):
                    logger.debug(
                        "Secondary query '%s' (keyword '%s') page %d returned HTTP 404 (0 results).",
                        query, keyword, page_num,
                    )
                    last_error = None
                    break
                if _is_timeout(last_error):
                    if attempts_used > 0:
                        logger.error(
                            "Keyword '%s' (query '%s') page %d timed out after %s attempt(s) "
                            "(%ss each). Failing fast: %s",
                            keyword, query, page_num, attempts_used, page_timeout, last_error,
                        )
                else:
                    logger.warning(
                        "API request failed for keyword '%s' (query '%s') page %d: %s",
                        keyword, query, page_num, last_error,
                    )
                break

            docs = (
                (res_json or {})
                .get("response", {})
                .get("response", {})
                .get("docs", [])
            )
            if not docs:
                break
            document_keys = {
                str(_first_doc_value(doc, "id", "b_id", "b_bid_number", default=json.dumps(doc, sort_keys=True)))
                for doc in docs
            }
            if document_keys <= seen_documents:
                logger.warning("Search incomplete for query '%s': GeM repeated results on page %d.", query, page_num)
                break
            seen_documents.update(document_keys)
            scanned += len(docs)
            for doc in docs:
                t = doc_to_tender(doc, plan.canonical_keyword)
                bid_no = t.get("bid_no")
                if not bid_no or bid_no in seen_bid_nos:
                    continue
                if not matches_search_result(t, plan):
                    excluded += 1
                    logger.debug(
                        "Discarding %s: card does not verify search concept '%s'",
                        bid_no, plan.concept_id,
                    )
                    continue

                if min_days_left is not None or max_days_left is not None:
                    end_dt = parse_gem_date(t.get("end_date"))
                    if not end_dt:
                        outside_dates += 1
                        logger.debug(
                            "Skipping tender %s: deadline is not parseable.", bid_no
                        )
                        continue
                    rem_days = (end_dt - now).total_seconds() / 86400.0
                    min_d = float(min_days_left) if min_days_left is not None else 0.0
                    max_d = float(max_days_left) if max_days_left is not None else 9999.0
                    if not (min_d <= rem_days <= max_d):
                        outside_dates += 1
                        logger.debug(
                            "Skipping tender %s (%.1f days left) - outside "
                            "filter window [%.1f-%.1f] days.",
                            bid_no, rem_days, min_d, max_d,
                        )
                        continue

                seen_bid_nos.add(bid_no)
                tenders.append(t)
                matching_target_count += 1

            if target_count and matching_target_count >= target_count:
                logger.info(
                    "Keyword '%s': Target goal reached (%d/%d unique tenders) "
                    "with query '%s' on page %d.",
                    keyword, matching_target_count, target_count, query, page_num,
                )
                break

            total_found = (res_json or {}).get("response", {}).get("response", {}).get("numFound")
            if total_found is not None:
                try:
                    if scanned >= int(total_found):
                        break
                except (ValueError, TypeError):
                    pass
        else:
            logger.warning(
                "Search incomplete for query '%s': page limit %d reached; more results may exist.",
                query, safety_max_pages,
            )

        if telemetry is not None:
            telemetry["listings_scanned"] += scanned
            if last_error is None:
                telemetry["queries_succeeded"] += 1
            else:
                telemetry["queries_failed"] += 1
                if failed_page == 1:
                    telemetry["page1_failures"] += 1
                if _is_transient_connection_error(last_error):
                    telemetry["connection_failures"] += 1
                telemetry["error_types"].append(classify_query_error(last_error))

        logger.info(
            "Query '%s': scanned %d listings; %d unrelated, %d outside date window; %d unique matches so far.",
            query, scanned, excluded, outside_dates, len(tenders),
        )

        if last_error is not None and not _is_transient_http_error(last_error):
            break
        if target_count and matching_target_count >= target_count:
            break
    return tenders
