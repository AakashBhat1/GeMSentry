"""GeM PDF embedded annexure extraction and filename classification."""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from pypdf import PdfReader

from gemsentry.sources.gem.policy import GEM_ANNEXURE_NOTICE

logger = logging.getLogger("gemsentry.crm.annexures")

DEFAULT_MAX_ANNEXURE_BYTES = 25 * 1024 * 1024  # 25 MiB

BOILERPLATE_SUBSTRINGS = (
    "gtc/pdfbydate",
    "/apis/v1/gtc",
    "/terms-and-conditions",
    "/privacy-policy",
    "/user-manual",
    "/contact-us",
)

_SAFE_FILENAME_RX = re.compile(r"[^A-Za-z0-9._-]+")
_GEM_PRIMARY_BID_RX = re.compile(
    r"^(?:(?:first|second|third|fourth|fifth)[-_])?"
    r"(?:gem[-_]bidding[-_]\d+|gem[-_]\d{4}[-_][a-z]+[-_]\d+|tender[-_]document[-_][a-z0-9_-]+)"
    r"(?:\s*\(\d+\))?\.pdf$",
    re.IGNORECASE,
)


def is_safe_gem_url(url: str) -> bool:
    """Allow strictly HTTPS URLs hosted on gem.gov.in or *.gem.gov.in on standard port 443."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False

    if parsed.scheme.lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.port not in (None, 443):
        return False

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return host == "gem.gov.in" or host.endswith(".gem.gov.in")


def is_boilerplate_gem_url(url: str) -> bool:
    """Return True for generic GeM GTC / policy boilerplate links rather than bid annexures."""
    low = (url or "").strip().lower()
    if not low:
        return True
    for token in BOILERPLATE_SUBSTRINGS:
        if token in low:
            return True

    parsed = urlparse(low)
    clean_path = parsed.path.rstrip("/")
    if not clean_path and not parsed.query:
        return True
    if clean_path.endswith("/downloadomppdfile"):
        return True
    if clean_path in ("/terms", "/privacy", "/help", "/contact", "/training"):
        return True
    return False


def sanitize_filename(name: str, fallback: str = "annexure.pdf") -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    # Normalize browser copy suffix like "file (1).pdf" -> "file_1.pdf" or keep clean stem
    base = re.sub(r"\s+\((\d+)\)(?=\.[A-Za-z0-9]{1,8}$)", r"_\1", base)
    cleaned = _SAFE_FILENAME_RX.sub("_", base)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    if not cleaned:
        return fallback
    if "." not in cleaned:
        ext = os.path.splitext(fallback)[1] or ".pdf"
        cleaned = f"{cleaned}{ext}"
    return cleaned[:180]


def _filename_from_gem_url(url: str, index: int = 1) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    for key in ("fileDownloadPath", "file", "filename", "path", "doc"):
        vals = qs.get(key)
        if vals and vals[0]:
            candidate = os.path.basename(unquote(vals[0]).replace("\\", "/"))
            if candidate and "." in candidate:
                return sanitize_filename(candidate, fallback=f"annexure_{index}.pdf")

    path_base = os.path.basename(unquote(parsed.path).rstrip("/"))
    if path_base and "." in path_base:
        return sanitize_filename(path_base, fallback=f"annexure_{index}.pdf")
    if path_base and path_base.isdigit():
        return f"gem_doc_{path_base}.pdf"
    return f"gem_annexure_{index}.pdf"


def classify_gem_url(url: str, filename: str = "") -> str:
    """Classify a GeM embedded link into boq | atc | tech_spec | annexure."""
    u_low = (url or "").lower()
    f_low = (filename or os.path.basename(urlparse(u_low).path)).lower()
    ext = os.path.splitext(f_low)[1]

    if (
        ext in (".csv", ".xls", ".xlsx")
        or "boqlineitemsdocument" in u_low
        or re.search(r"(?:^|[_\-\s/])(?:boq|price[_-]?bid|line[_-]?items)", f_low)
    ):
        return "boq"

    if (
        "/slafds" in u_low
        or "buyeratc" in f_low
        or "buyeratc" in u_low
        or re.search(r"(?:^|[_\-\s/])(?:atc\d*|t_and_c|corrigendum)", f_low)
    ):
        return "atc"

    if (
        "specificationdocument" in u_low
        or re.search(
            r"(?:spec|gsqr|qrs|tech[_-]?qr|datasheet|datasht|catalogue|scope|sow\b|technical)",
            f_low,
        )
    ):
        return "tech_spec"

    if "boqdocument" in u_low or "/boq/" in u_low:
        return "boq"

    return "annexure"


def classify_local_filename(filename: str, primary_bid_filename: str | None = None) -> str:
    """Classify a local dossier filename into rfp | tech_spec | boq | atc | annexure | other."""
    base = os.path.basename((filename or "").replace("\\", "/")).strip()
    if not base:
        return "other"

    low = base.lower()
    stem, ext = os.path.splitext(low)

    if primary_bid_filename:
        prim_base = os.path.basename(primary_bid_filename.replace("\\", "/")).strip().lower()
        if prim_base and low == prim_base:
            return "rfp"

    # Check explicit BOQ / ATC / Spec markers BEFORE generic GeM name substrings
    # (e.g. "Technical_Specification_GEM2026B7733568.docx" is tech_spec, not rfp).
    if ext in (".csv", ".xls", ".xlsx") or re.search(
        r"(?:^|[_\-\s])(?:boq|price[_-]?bid|bill[_-]?of[_-]?quant)", stem
    ):
        return "boq"

    if re.search(r"(?:^|[_\-\s])(?:atc[a-z0-9]*|buyeratc|t_and_c|corrigendum)", stem):
        return "atc"

    if re.search(
        r"(?:spec|gsqr|qrs|tech[_-]?qr|datasheet|datasht|catalogue|scope|sow\b|tech[_-]?pack|tech[_-]?pages)",
        stem,
    ):
        return "tech_spec"

    if _GEM_PRIMARY_BID_RX.match(base):
        return "rfp"

    if primary_bid_filename is None and ext == ".pdf" and re.search(
        r"(?:^|[_\-\s])(?:rfp[a-z0-9]*|tender\d*|tenderdocsall|bidding|eoi|final_tender_doc|draft_tender|solar_final_rfp)",
        stem,
    ):
        return "rfp"

    if ext in (".pdf", ".doc", ".docx", ".zip") and (
        re.search(r"(?:annex|attach|performa|qa_doc|^cs_|^rfp)", stem)
        or re.match(r"^\d{7,14}(?:[_\s()-]+\d+)?$", stem)
        or re.match(r"^work_\d+", stem)
    ):
        return "annexure"

    return "other"


def _deref(obj: Any) -> Any:
    if hasattr(obj, "get_object"):
        try:
            return obj.get_object()
        except Exception:
            return obj
    return obj


def extract_pdf_annexure_links(pdf_path: str) -> list[dict[str, Any]]:
    """Extract unique embedded https://*.gem.gov.in/... annexure links from PDF annotations."""
    if not pdf_path or not os.path.isfile(pdf_path):
        return []

    results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    try:
        reader = PdfReader(pdf_path)
        for page_idx, page in enumerate(reader.pages):
            annots = page.annotations or []
            for raw_annot in annots:
                annot = _deref(raw_annot)
                if not isinstance(annot, dict):
                    continue
                action = _deref(annot.get("/A"))
                if not isinstance(action, dict):
                    continue
                uri_obj = _deref(action.get("/URI"))
                if not uri_obj:
                    continue
                uri = str(uri_obj).strip()
                if not uri or uri in seen_urls:
                    continue
                if not is_safe_gem_url(uri):
                    continue
                if is_boilerplate_gem_url(uri):
                    continue

                seen_urls.add(uri)
                fname = _filename_from_gem_url(uri, index=len(results) + 1)
                kind = classify_gem_url(uri, fname)
                results.append(
                    {
                        "url": uri,
                        "filename": fname,
                        "kind": kind,
                        "file_kind": kind,
                        "page": page_idx + 1,
                    }
                )
    except Exception as exc:
        logger.warning("Could not extract PDF annexure links from %s: %s", pdf_path, exc)

    return results


def download_gem_annexures(
    links: list[dict[str, Any] | str],
    dest_dir: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """GeM annexures are never fetched automatically (see ``gemsentry.sources.gem.policy``).

    This stays the one entry point the CRM dossier and vendor-pack callers use,
    so each of them shows the same notice instead of failing against GeM's
    bot protection. Annexures now arrive in the manual import ZIP. Returns
    ``(saved_files, warnings)``: nothing saved, and the notice when there were
    links to fetch.
    """
    if not links:
        return [], []
    logger.info("Skipped %d GeM annexure link(s) for %s: manual import only.", len(links), dest_dir)
    return [], [GEM_ANNEXURE_NOTICE]
