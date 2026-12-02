"""Vendor Technical Pack builder, 3-layer multi-order link deduplicator, and background worker.

Builds a clean, non-censored Vendor Technical Pack for confidential OEM partners (such as
Dylog ITES for Drone / UAV tenders):
- Never includes the Main GeM Bid PDF, Bid Number, EMD amount, or Bidder/OEM Turnover gates.
- Downloads embedded Technical Spec, BOQ (.xlsx/.xls/.csv), and Buyer ATC links from the RFP.
- Deduplicates multi-order links at 3 levels:
  1. Exact URL (collapses repeated item links across multi-schedule pages)
  2. Exact SHA-256 file bytes
  3. Normalized extracted text/sheet fingerprint + optional Antigravity AI semantic check
- Generates an instant deterministic pack from the RFP's specification and below-ATC sections,
  then upgrades active tenders in the background via headless Antigravity CLI
  (``gemini-4-hydrogen-high``), cached by content fingerprint so each tender runs once.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import logging
import mimetypes
import os
import queue
import re
import shutil
import threading
from typing import Any
import zipfile

import openpyxl
from pypdf import PdfReader

import paths
from gemsentry.crm.agy_extractor import (
    AgyExtractionError,
    AgyRateLimitError,
    extract_vendor_pack_with_agy,
    is_financial_gate_clause,
    redact_bid_identifiers,
    resolve_agy_binary,
)
from gemsentry.crm.annexures import (
    classify_gem_url,
    classify_local_filename,
    download_gem_annexures,
    extract_pdf_annexure_links,
    is_boilerplate_gem_url,
    is_safe_gem_url,
    sanitize_filename,
    _deref,
)
from gemsentry.crm.repository import CRMRepository, safe_bid_slug
from gemsentry.pdf_text import extract_text

logger = logging.getLogger("gemsentry.crm.vendor_pack")

MAX_MAIN_DOC_CHARS = 42_000
MAX_ATTACH_DOC_CHARS = 16_000
MAX_DOCX_XML_BYTES = 8 * 1024 * 1024
_XML_TAG_RX = re.compile(r"<[^>]+>")
_NORM_TOKEN_RX = re.compile(r"[^a-z0-9]+")
_BID_LEAK_DETECT_RX = re.compile(
    r"(?<![A-Za-z0-9])GEM\s*[/\-_]\s*\d{4}\s*[/\-_]\s*[A-Za-z]+\s*[/\-_]\s*\d+(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_TURNOVER_DETECT_RX = re.compile(
    r"\b(?:minimum\s+average\s+annual\s+turnover|bidder\s+turnover|oem\s+(?:average\s+)?turnover)\b",
    re.IGNORECASE,
)


def make_ref_code(bid_no: str) -> str:
    """Return a deterministic, non-reversible reference code for a tender (never leaks bid_no)."""
    digest = hashlib.sha256(f"gemsentry-vendor-ref:v1:{bid_no.strip()}".encode()).hexdigest()
    return f"VP-{digest[:8].upper()}"


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_vendor_filename(kind: str, index: int, raw_name: str, ai_label: str = "") -> str:
    """Build a clean, bid-number-free vendor filename preserving the original extension."""
    ext = os.path.splitext(raw_name)[1].lower() or ".pdf"
    if ai_label:
        stem = redact_bid_identifiers(ai_label)
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_-")
        if stem:
            return sanitize_filename(f"{stem[:90]}{ext}")

    # Strip GeM bid numbers, UUID hashes, and timestamps from raw buyer filenames
    base_stem = os.path.splitext(os.path.basename(raw_name))[0]
    base_stem = redact_bid_identifiers(base_stem)
    base_stem = re.sub(r"\b[0-9a-f]{16,}\b", "", base_stem, flags=re.IGNORECASE)
    base_stem = re.sub(r"\d{4}-\d{2}-\d{2}[-_]\d{2}[-_]\d{2}[-_]\d{2}", "", base_stem)
    base_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", base_stem).strip("_-")

    prefix_map = {
        "tech_spec": "Technical_Specification",
        "boq": "BOQ_Schedule",
        "atc": "Buyer_ATC_Terms",
        "annexure": "Technical_Annexure",
    }
    prefix = prefix_map.get(kind, "Tender_Document")
    if base_stem and not base_stem.isdigit() and len(base_stem) >= 4 and not base_stem.lower().startswith("gem_doc"):
        return sanitize_filename(f"{prefix}_{index}_{base_stem[:50]}{ext}")
    return sanitize_filename(f"{prefix}_{index}{ext}")


def count_raw_pdf_link_occurrences(pdf_path: str) -> Counter[str]:
    """Count raw occurrences of each embedded GeM URL across all pages (for multi-order stats)."""
    counts: Counter[str] = Counter()
    if not pdf_path or not os.path.isfile(pdf_path):
        return counts
    try:
        reader = PdfReader(pdf_path)
        for page in reader.pages:
            for raw_annot in page.annotations or []:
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
                if is_safe_gem_url(uri) and not is_boilerplate_gem_url(uri):
                    counts[uri] += 1
    except Exception as exc:
        logger.debug("Could not count raw PDF link occurrences in %s: %s", pdf_path, exc)
    return counts


def extract_attachment_text(path: str, max_pages: int = 25) -> str:
    """Extract plain text from PDF, DOCX, XLSX, CSV, or TXT attachments for deduplication & AI."""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".pdf":
            return extract_text(path, max_pages=max_pages) or ""
        if ext == ".docx":
            with zipfile.ZipFile(path, "r") as zf:
                info = zf.getinfo("word/document.xml")
                if info.file_size > MAX_DOCX_XML_BYTES:
                    return ""
                xml_bytes = zf.read("word/document.xml")
            xml_str = xml_bytes.decode("utf-8", errors="replace")
            xml_str = xml_str.replace("</w:p>", "\n").replace("<w:tab/>", " ")
            return _XML_TAG_RX.sub(" ", xml_str).strip()
        if ext in (".xlsx", ".xlsm"):
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
            lines: list[str] = []
            try:
                for ws in wb.worksheets:
                    lines.append(f"[Sheet: {ws.title}]")
                    for idx, row in enumerate(ws.iter_rows(values_only=True)):
                        if idx >= 300:
                            break
                        vals = [str(c).strip() for c in row if c not in (None, "")]
                        if vals:
                            lines.append(" | ".join(vals))
            finally:
                wb.close()
            return "\n".join(lines)
        if ext in (".csv", ".txt"):
            with open(path, "rb") as fh:
                raw = fh.read(2 * 1024 * 1024)
            return raw.decode("utf-8-sig", errors="replace")
    except Exception as exc:
        logger.debug("Attachment text read skipped for %s: %s", os.path.basename(path), exc)
    return ""


def normalized_text_fingerprint(text: str) -> str:
    """Compute a normalized text digest to catch multi-order wrapper PDFs with identical specs."""
    if not text or len(text.strip()) < 40:
        return ""
    scrubbed = redact_bid_identifiers(text.lower())
    # Strip standalone timestamps/dates so wrapper metadata differences don't mask identical specs
    scrubbed = re.sub(r"\b\d{1,4}[-/:]\d{1,2}[-/:]\d{1,4}\b", " ", scrubbed)
    compact = _NORM_TOKEN_RX.sub(" ", scrubbed).strip()
    if len(compact) < 40:
        return ""
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()


def detect_attachment_leak_flags(text: str) -> list[str]:
    flags: list[str] = []
    if not text:
        return flags
    if _BID_LEAK_DETECT_RX.search(text):
        flags.append("contains_bid_no")
    if _TURNOVER_DETECT_RX.search(text):
        flags.append("contains_turnover_clause")
    return flags


def extract_deterministic_sections(
    rfp_text: str,
    scraped: dict[str, Any] | None,
    analysis: dict[str, Any] | None,
    dell_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract vendor-safe Brief, Technical Specs, and Below-ATC criteria deterministically."""
    scraped = scraped or {}
    analysis = analysis or {}
    dell_review = dell_review or {}

    title = redact_bid_identifiers(str(scraped.get("title") or analysis.get("primary_item") or "Drone / UAV Procurement"))
    qty = str(scraped.get("quantity") or "").strip()
    item_cat = redact_bid_identifiers(str(analysis.get("item_category") or scraped.get("item_category") or ""))
    loc = str(analysis.get("consignee_state") or scraped.get("location") or "").strip()

    # Prefer Dell's plain `what_is_asked` description when available (redacted of any bid IDs)
    dell_asked = redact_bid_identifiers(str(dell_review.get("what_is_asked") or ""))
    if dell_asked and not is_financial_gate_clause(dell_asked):
        brief = dell_asked
    else:
        parts = [f"Procurement requirement: {title}."]
        if qty:
            parts.append(f"Total stated quantity: {qty}.")
        if item_cat and item_cat.lower() != title.lower():
            parts.append(f"Category / schedule: {item_cat[:240]}.")
        if loc:
            parts.append(f"Consignee region: {loc}.")
        brief = " ".join(parts)

    scope_items: list[dict[str, str]] = []
    if title:
        scope_items.append({"item": title[:260], "quantity": qty or "As per BOQ / RFP", "notes": item_cat[:240]})

    tech_specs: list[dict[str, str]] = []
    atc_terms: list[dict[str, str]] = []
    warranty_summary = ""
    delivery_summary = redact_bid_identifiers(str(dell_review.get("delivery_and_location") or ""))

    if rfp_text:
        lines = [ln.strip() for ln in rfp_text.splitlines() if ln.strip()]

        # Extract Warranty & Delivery lines from RFP text
        for ln in lines:
            low = ln.lower()
            if not warranty_summary and ("warranty" in low or "cmc" in low or "comprehensive maintenance" in low):
                if not is_financial_gate_clause(ln) and len(ln) <= 260:
                    warranty_summary = redact_bid_identifiers(ln)
            if not delivery_summary and ("delivery days" in low or "delivery period" in low):
                if len(ln) <= 220:
                    delivery_summary = redact_bid_identifiers(ln)

        # Locate inline Technical Specifications section
        spec_start = -1
        spec_end = len(lines)
        atc_start = -1
        for i, ln in enumerate(lines):
            low = ln.lower()
            if spec_start < 0 and (
                "technical specifications" in low
                or "specification document" in low
                or "itemwise consignee" in low
            ):
                spec_start = i + 1
            if "consignees/reporting officer" in low and spec_start >= 0 and spec_end == len(lines):
                spec_end = i
            if "buyer added bid specific terms" in low or "additional terms and conditions" in low:
                atc_start = i + 1
                if spec_start >= 0 and spec_end == len(lines):
                    spec_end = i

        if spec_start >= 0:
            for ln in lines[spec_start:min(spec_end, spec_start + 80)]:
                clean_ln = redact_bid_identifiers(ln)
                if (
                    len(clean_ln) < 6
                    or is_financial_gate_clause(clean_ln)
                    or "click here to view" in clean_ln.lower()
                    or "specification document" in clean_ln.lower()
                ):
                    continue
                if ":" in clean_ln or "|" in clean_ln:
                    sep = ":" if ":" in clean_ln else "|"
                    left, right = clean_ln.split(sep, 1)
                    if left.strip() and right.strip():
                        tech_specs.append({"parameter": left.strip()[:160], "requirement": right.strip()[:400]})
                elif len(tech_specs) < 18 and len(clean_ln) > 12:
                    tech_specs.append({"parameter": "Specification", "requirement": clean_ln[:400]})
                if len(tech_specs) >= 25:
                    break

        if atc_start >= 0:
            buffer: list[str] = []
            for ln in lines[atc_start:min(len(lines), atc_start + 120)]:
                low = ln.lower()
                if "disclaimer" in low and len(low) < 40:
                    break
                if "buyer uploaded atc document" in low or "click here to view" in low:
                    continue
                clean_ln = redact_bid_identifiers(ln)
                if not clean_ln:
                    continue
                if re.match(r"^(?:\d+[\.\)]\s+|[a-z][\.\)]\s+|•\s+)", clean_ln):
                    if buffer:
                        joined = " ".join(buffer)
                        if not is_financial_gate_clause(joined):
                            atc_terms.append({"topic": "ATC Requirement", "detail": joined[:550]})
                    buffer = [clean_ln]
                else:
                    buffer.append(clean_ln)
                if len(atc_terms) >= 20:
                    break
            if buffer and len(atc_terms) < 20:
                joined = " ".join(buffer)
                if not is_financial_gate_clause(joined):
                    atc_terms.append({"topic": "ATC Requirement", "detail": joined[:550]})

    if warranty_summary and not any("warranty" in t["detail"].lower() for t in atc_terms):
        atc_terms.insert(0, {"topic": "Warranty / Support", "detail": warranty_summary})
    if analysis.get("mii_required") in ("yes", "Yes", True):
        atc_terms.append({"topic": "Make in India (MII)", "detail": "Make in India / Local Content compliance stated in bid."})

    return {
        "summary_brief": brief[:1500],
        "scope_items": scope_items,
        "technical_specs": tech_specs,
        "atc_terms": atc_terms,
        "warranty_summary": warranty_summary[:400],
        "delivery_summary": delivery_summary[:400],
    }


def collect_and_dedupe_pack_files(
    bid_no: str,
    ref_code: str,
    rfp_pdf_abs: str | None,
    tenders_root: str,
    *,
    allow_network_download: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect, download, and 3-layer deduplicate all vendor-eligible embedded documents."""
    warnings: list[str] = []
    if not rfp_pdf_abs or not os.path.isfile(rfp_pdf_abs):
        return [], warnings

    tenders_root_abs = os.path.abspath(tenders_root)
    pack_dir_abs = os.path.abspath(os.path.join(tenders_root_abs, "_vendor_packs", ref_code))
    if os.path.commonpath([tenders_root_abs, pack_dir_abs]) != tenders_root_abs:
        raise ValueError("Invalid vendor pack storage path.")
    os.makedirs(pack_dir_abs, exist_ok=True)

    rfp_sha = _sha256_file(rfp_pdf_abs)
    raw_url_counts = count_raw_pdf_link_occurrences(rfp_pdf_abs)
    links = extract_pdf_annexure_links(rfp_pdf_abs)

    # First reuse any already-downloaded files sitting in <bid_dir>/annexures/
    bid_dir = os.path.dirname(os.path.abspath(rfp_pdf_abs))
    local_annex_dir = os.path.join(bid_dir, "annexures")
    candidates_raw: list[dict[str, Any]] = []

    if os.path.isdir(local_annex_dir):
        for fname in sorted(os.listdir(local_annex_dir)):
            if fname.startswith("."):
                continue
            full = os.path.join(local_annex_dir, fname)
            if not os.path.isfile(full):
                continue
            kind = classify_local_filename(fname, primary_bid_filename=os.path.basename(rfp_pdf_abs))
            if kind == "rfp":
                continue
            if kind == "other":
                kind = "annexure"
            candidates_raw.append(
                {
                    "abs_path": full,
                    "original_filename": fname,
                    "file_kind": kind,
                    "source_url": "",
                }
            )

    if allow_network_download and links:
        dl_saved, dl_warns = download_gem_annexures(links, pack_dir_abs)
        warnings.extend(dl_warns)
        for item in dl_saved:
            candidates_raw.append(
                {
                    "abs_path": item["abs_path"],
                    "original_filename": item.get("original_filename") or item["filename"],
                    "file_kind": item.get("file_kind") or classify_gem_url(item.get("source_url", ""), item["filename"]),
                    "source_url": item.get("source_url") or "",
                }
            )

    # Also include existing files already cached inside pack_dir_abs from earlier runs
    for fname in sorted(os.listdir(pack_dir_abs)):
        if fname.startswith("."):
            continue
        full = os.path.join(pack_dir_abs, fname)
        if not os.path.isfile(full):
            continue
        if any(os.path.abspath(c["abs_path"]) == os.path.abspath(full) for c in candidates_raw):
            continue
        kind = classify_local_filename(fname, primary_bid_filename=os.path.basename(rfp_pdf_abs))
        if kind == "rfp":
            continue
        candidates_raw.append(
            {
                "abs_path": full,
                "original_filename": fname,
                "file_kind": "annexure" if kind == "other" else kind,
                "source_url": "",
            }
        )

    seen_shas: set[str] = {rfp_sha}
    by_text_fp: dict[str, dict[str, Any]] = {}
    unique_items: list[dict[str, Any]] = []
    kind_counters: Counter[str] = Counter()

    for cand in candidates_raw:
        src_abs = os.path.abspath(cand["abs_path"])
        if not os.path.isfile(src_abs):
            continue
        f_sha = _sha256_file(src_abs)
        src_url = cand.get("source_url") or ""
        url_dups = max(1, int(raw_url_counts.get(src_url, 1))) if src_url else 1

        # Layer 2: Exact SHA-256 byte deduplication (also blocks accidental copy of Main RFP)
        if f_sha in seen_shas:
            for prev in unique_items:
                if prev["sha256"] == f_sha:
                    prev["duplicate_count"] += url_dups
            continue
        seen_shas.add(f_sha)

        extracted_txt = extract_attachment_text(src_abs)
        txt_fp = normalized_text_fingerprint(extracted_txt)

        # Layer 3: Normalized text content deduplication across distinct multi-order URLs
        if txt_fp and txt_fp in by_text_fp:
            by_text_fp[txt_fp]["duplicate_count"] += url_dups
            warnings.append(
                f"Collapsed duplicate multi-order document '{cand['original_filename']}' (identical content)."
            )
            continue

        kind = cand["file_kind"] if cand["file_kind"] in ("tech_spec", "boq", "atc", "annexure") else "annexure"
        kind_counters[kind] += 1
        clean_name = _clean_vendor_filename(kind, kind_counters[kind], cand["original_filename"])

        dest_abs = os.path.abspath(os.path.join(pack_dir_abs, f"{f_sha[:10]}_{clean_name}"))
        if os.path.abspath(src_abs) != dest_abs and not os.path.exists(dest_abs):
            shutil.copy2(src_abs, dest_abs)
        final_abs = dest_abs if os.path.isfile(dest_abs) else src_abs
        rel_to_tenders = os.path.relpath(final_abs, tenders_root_abs).replace("\\", "/")

        mime = mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
        leak_flags = detect_attachment_leak_flags(extracted_txt)
        record = {
            "bid_no": bid_no,
            "clean_filename": clean_name,
            "original_filename": cand["original_filename"],
            "rel_path": rel_to_tenders,
            "file_kind": kind,
            "mime_type": mime,
            "size_bytes": os.path.getsize(final_abs),
            "sha256": f_sha,
            "text_fingerprint": txt_fp,
            "source_url": src_url,
            "extracted_text": extracted_txt,
            "ai_description": "",
            "duplicate_count": url_dups,
            "leak_flags": leak_flags,
            "vendor_visible": 1,
        }
        unique_items.append(record)
        if txt_fp:
            by_text_fp[txt_fp] = record

    return unique_items, warnings


def build_or_refresh_vendor_pack(
    repo: CRMRepository,
    bid_no: str,
    scraped: dict[str, Any] | None,
    rfp_pdf_abs: str | None,
    *,
    tenders_root: str | None = None,
    use_agy: bool = False,
    force_agy: bool = False,
    allow_network_download: bool = True,
    agy_runner_fn=extract_vendor_pack_with_agy,
) -> dict[str, Any]:
    """Build or refresh the Vendor Technical Pack and deduplicated attachments for ``bid_no``."""
    clean_bid = str(bid_no or "").strip()
    if not clean_bid:
        raise ValueError("bid_no is required.")

    troot = os.path.abspath(tenders_root or paths.TENDERS_DIR)
    existing = repo.get_vendor_pack(clean_bid) or {}
    ref_code = existing.get("ref_code") or make_ref_code(clean_bid)

    analysis = (scraped or {}).get("analysis") or {}
    bline_id = str(((analysis.get("business_line") or {}).get("id") if isinstance(analysis, dict) else "") or existing.get("business_line_id") or "")

    rfp_text = ""
    rfp_sha = ""
    if rfp_pdf_abs and os.path.isfile(rfp_pdf_abs):
        rfp_sha = _sha256_file(rfp_pdf_abs)
        try:
            rfp_text = extract_text(rfp_pdf_abs, max_pages=40) or ""
        except Exception as exc:
            logger.warning("Could not read RFP PDF %s for vendor pack: %s", rfp_pdf_abs, exc)

    deduped_files, warnings = collect_and_dedupe_pack_files(
        clean_bid,
        ref_code,
        rfp_pdf_abs,
        troot,
        allow_network_download=allow_network_download,
    )

    fp_parts = [rfp_sha] + sorted(f["sha256"] for f in deduped_files)
    content_fp = hashlib.sha256("|".join(fp_parts).encode("utf-8")).hexdigest()[:24]

    # Preserve existing admin visibility overrides by sha256
    existing_files_by_sha = {
        f["sha256"]: f for f in repo.list_vendor_pack_files(clean_bid, vendor_only=False)
    }

    already_agy_fresh = (
        existing.get("extraction_source") == "agy"
        and existing.get("extraction_status") == "ready"
        and existing.get("content_fingerprint") == content_fp
    )
    if already_agy_fresh and not force_agy:
        for item in deduped_files:
            prev_f = existing_files_by_sha.get(item["sha256"])
            repo.upsert_vendor_pack_file(
                {
                    **item,
                    "clean_filename": (prev_f or {}).get("clean_filename") or item["clean_filename"],
                    "ai_description": (prev_f or {}).get("ai_description") or item["ai_description"],
                    "vendor_visible": (prev_f or {}).get("vendor_visible", item["vendor_visible"]),
                }
            )
        refreshed = repo.get_vendor_pack(clean_bid)
        assert refreshed is not None
        refreshed["pack_files"] = repo.list_vendor_pack_files(clean_bid, vendor_only=False)
        return refreshed

    dell_review = existing.get("dell_review") if isinstance(existing.get("dell_review"), dict) else {}
    det = extract_deterministic_sections(rfp_text, scraped, analysis, dell_review=dell_review)

    extraction_source = existing.get("extraction_source") if already_agy_fresh else "deterministic"
    extraction_status = "ready"
    extraction_model = existing.get("extraction_model") or ""
    pack_sections = det

    if use_agy and rfp_text:
        docs_for_ai: list[dict[str, Any]] = [
            {
                "doc_index": 0,
                "kind": "rfp_body",
                "label": "Main RFP Document (extract technical & operational ATC only)",
                "text": rfp_text[:MAX_MAIN_DOC_CHARS],
            }
        ]
        for idx, f_item in enumerate(deduped_files, start=1):
            docs_for_ai.append(
                {
                    "doc_index": idx,
                    "kind": f_item["file_kind"],
                    "label": f_item["clean_filename"],
                    "text": (f_item.get("extracted_text") or "")[:MAX_ATTACH_DOC_CHARS],
                }
            )

        try:
            ai_res = agy_runner_fn(docs_for_ai)
            ai_out = ai_res.output
            pack_sections = {
                "summary_brief": ai_out["summary_brief"] or det["summary_brief"],
                "scope_items": ai_out["scope_items"] or det["scope_items"],
                "technical_specs": ai_out["technical_specs"] or det["technical_specs"],
                "atc_terms": ai_out["atc_terms"] or det["atc_terms"],
                "warranty_summary": ai_out["warranty_summary"] or det["warranty_summary"],
                "delivery_summary": ai_out["delivery_summary"] or det["delivery_summary"],
            }
            extraction_source = "agy"
            extraction_status = "ready"
            extraction_model = ai_res.model

            att_map = {a["doc_index"]: a for a in ai_out.get("attachments") or []}
            for idx, f_item in enumerate(deduped_files, start=1):
                ai_att = att_map.get(idx)
                if not ai_att:
                    continue
                if ai_att.get("clean_label"):
                    f_item["clean_filename"] = _clean_vendor_filename(
                        f_item["file_kind"], idx, f_item["original_filename"], ai_label=ai_att["clean_label"]
                    )
                if ai_att.get("summary"):
                    f_item["ai_description"] = ai_att["summary"]
                if ai_att.get("contains_bid_no_or_turnover") and "ai_flagged_sensitive_text" not in f_item["leak_flags"]:
                    f_item["leak_flags"].append("ai_flagged_sensitive_text")
                if ai_att.get("keep_for_vendor") is False:
                    f_item["vendor_visible"] = 0
                    warnings.append(f"AI hid duplicate/non-technical attachment '{f_item['original_filename']}'.")
        except AgyRateLimitError as exc:
            warnings.append(f"AI extraction deferred (quota/pacer): {exc}")
        except AgyExtractionError as exc:
            warnings.append(f"AI extraction fallback to deterministic parser: {exc}")

    for f_item in deduped_files:
        prev_f = existing_files_by_sha.get(f_item["sha256"])
        # Respect prior manual admin toggle when re-building
        vis = prev_f["vendor_visible"] if prev_f is not None else f_item["vendor_visible"]
        if f_item["leak_flags"]:
            warnings.append(
                f"Attachment '{f_item['clean_filename']}' flagged: {', '.join(f_item['leak_flags'])}."
            )
        repo.upsert_vendor_pack_file(
            {
                "bid_no": clean_bid,
                "clean_filename": f_item["clean_filename"],
                "original_filename": f_item["original_filename"],
                "rel_path": f_item["rel_path"],
                "file_kind": f_item["file_kind"],
                "mime_type": f_item["mime_type"],
                "size_bytes": f_item["size_bytes"],
                "sha256": f_item["sha256"],
                "text_fingerprint": f_item["text_fingerprint"],
                "source_url": f_item["source_url"],
                "ai_description": f_item["ai_description"],
                "duplicate_count": f_item["duplicate_count"],
                "leak_flags_json": f_item["leak_flags"],
                "vendor_visible": vis,
            }
        )

    saved_pack = repo.upsert_vendor_pack(
        {
            "bid_no": clean_bid,
            "bid_slug": safe_bid_slug(clean_bid),
            "ref_code": ref_code,
            "business_line_id": bline_id,
            "content_fingerprint": content_fp,
            "extraction_source": extraction_source,
            "extraction_status": extraction_status,
            "extraction_model": extraction_model,
            "summary_brief": pack_sections["summary_brief"],
            "scope_items_json": pack_sections["scope_items"],
            "technical_specs_json": pack_sections["technical_specs"],
            "atc_terms_json": pack_sections["atc_terms"],
            "warranty_summary": pack_sections["warranty_summary"],
            "delivery_summary": pack_sections["delivery_summary"],
            "admin_warnings_json": warnings,
        }
    )
    saved_pack["pack_files"] = repo.list_vendor_pack_files(clean_bid, vendor_only=False)
    return saved_pack


class VendorPackWorker:
    """Single-flight background worker that runs headless ``agy`` on scraped Drone tenders."""

    def __init__(self) -> None:
        self._queue: queue.PriorityQueue[tuple[int, int, str]] = queue.PriorityQueue()
        self._queued_bids: set[str] = set()
        self._seq = 0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def enqueue(self, bid_no: str, *, priority: int = 10) -> bool:
        clean = str(bid_no or "").strip()
        if not clean:
            return False
        with self._lock:
            if clean in self._queued_bids:
                return False
            self._seq += 1
            self._queued_bids.add(clean)
            self._queue.put((int(priority), self._seq, clean))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run_loop,
                    name="gemsentry-vendor-pack-worker",
                    daemon=True,
                )
                self._thread.start()
            return True

    def enqueue_scraped_drone_tenders(self, tenders: list[dict[str, Any]]) -> int:
        """Queue active scraped Drone tenders for Vendor Pack generation (shortlisted first)."""
        if not resolve_agy_binary():
            logger.debug("Skipping background agy queue: Antigravity CLI not found on PATH.")
            return 0
        queued = 0
        for t in tenders or []:
            an = t.get("analysis") or {}
            if an.get("is_expired") or an.get("auto_reject") or t.get("status") == "Rejected":
                continue
            bl_id = ((an.get("business_line") or {}).get("id") or "").strip().lower()
            if bl_id != "drone":
                continue
            if not t.get("local_pdf_path"):
                continue
            is_short = t.get("status") == "Shortlisted" or an.get("recommendation") == "Pursue"
            if self.enqueue(t.get("bid_no") or "", priority=1 if is_short else 5):
                queued += 1
        if queued:
            logger.info("Queued %d Drone tender(s) for background Antigravity Vendor Pack extraction.", queued)
        return queued

    def _run_loop(self) -> None:
        from gemsentry.crm import crm_service

        while True:
            try:
                _prio, _seq, bid_no = self._queue.get(timeout=5.0)
            except queue.Empty:
                return

            try:
                crm_service.extract_vendor_pack_for_bid(bid_no, use_agy=True, force_agy=False)
            except Exception as exc:
                logger.warning("Background vendor pack extraction warning for %s: %s", bid_no, exc)
            finally:
                with self._lock:
                    self._queued_bids.discard(bid_no)
                self._queue.task_done()


vendor_pack_worker = VendorPackWorker()
