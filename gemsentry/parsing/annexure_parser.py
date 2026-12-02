"""Local annexure PDF extraction and buyer-ATC procurement risk clause detection."""

from __future__ import annotations

import os
import re
from typing import Any

from gemsentry.constants import logger
from gemsentry.crm.annexures import classify_local_filename
from gemsentry.pdf_text import extract_text, file_digest

_SENTENCE_SPLIT_RX = re.compile(r"(?<=[.;])\s+")


def is_valid_pdf_header(path: str) -> bool:
    """Return True only when ``path`` is a regular file beginning with ``%PDF-``."""
    try:
        if not path or not os.path.isfile(path):
            return False
        with open(path, "rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def _is_within_directory(root_dir: str, candidate_path: str) -> bool:
    try:
        root_real = os.path.realpath(root_dir)
        cand_real = os.path.realpath(candidate_path)
        return os.path.commonpath([root_real, cand_real]) == root_real
    except (OSError, ValueError):
        return False


def read_local_annexure_texts(pdf_path: str, max_pages: int = 25) -> dict[str, Any]:
    """Read any downloaded ATC / technical-specification PDFs alongside ``pdf_path``.

    Pure local disk I/O (zero network requests), so offline ``rescore --reparse``
    runs deterministically. Checks both ``<bid_dir>/annexures/*.pdf`` and any
    sibling ``*.pdf`` files in ``<bid_dir>`` classified as ``atc`` / ``tech_spec``
    / ``annexure`` (e.g. fetched from the CRM dossier panel).
    """
    empty: dict[str, Any] = {
        "combined_text": "",
        "atc_text": "",
        "files": [],
        "kinds": [],
    }
    if not pdf_path or not os.path.isfile(pdf_path):
        return empty

    bid_dir = os.path.dirname(os.path.abspath(pdf_path))
    primary_name = os.path.basename(pdf_path)
    candidates: list[tuple[str, str]] = []

    annex_dir = os.path.join(bid_dir, "annexures")
    if os.path.isdir(annex_dir) and _is_within_directory(bid_dir, annex_dir):
        try:
            for fname in sorted(os.listdir(annex_dir)):
                if not fname.lower().endswith(".pdf"):
                    continue
                full = os.path.join(annex_dir, fname)
                if _is_within_directory(bid_dir, full) and is_valid_pdf_header(full):
                    kind = classify_local_filename(fname, primary_bid_filename=primary_name)
                    if kind in ("other", "rfp"):
                        kind = "annexure"
                    candidates.append((full, kind))
        except OSError as exc:
            logger.debug("Could not list annexures directory %s: %s", annex_dir, exc)

    try:
        for fname in sorted(os.listdir(bid_dir)):
            if fname == primary_name or not fname.lower().endswith(".pdf"):
                continue
            full = os.path.join(bid_dir, fname)
            if not _is_within_directory(bid_dir, full) or not is_valid_pdf_header(full):
                continue
            kind = classify_local_filename(fname, primary_bid_filename=primary_name)
            if kind in ("atc", "tech_spec", "annexure"):
                candidates.append((full, kind))
    except OSError as exc:
        logger.debug("Could not inspect bid directory %s: %s", bid_dir, exc)

    if not candidates:
        return empty

    seen_digests: set[str] = set()
    primary_digest = file_digest(pdf_path)
    if primary_digest:
        seen_digests.add(primary_digest)

    all_texts: list[str] = []
    atc_texts: list[str] = []
    parsed_files: list[str] = []
    parsed_kinds: set[str] = set()

    for full_path, kind in candidates:
        digest = file_digest(full_path)
        if digest:
            if digest in seen_digests:
                continue
            seen_digests.add(digest)
        try:
            extracted = extract_text(full_path, max_pages=max_pages)
        except Exception as exc:
            logger.warning("Could not parse annexure PDF %s: %s", full_path, exc)
            continue
        if not extracted or not extracted.strip():
            continue
        fname = os.path.basename(full_path)
        parsed_files.append(fname)
        parsed_kinds.add(kind)
        all_texts.append(extracted)
        if kind == "atc":
            atc_texts.append(extracted)

    return {
        "combined_text": "\n".join(all_texts),
        "atc_text": "\n".join(atc_texts),
        "files": parsed_files,
        "kinds": sorted(parsed_kinds),
    }


def _clause_window(text: str, start: int, end: int, reach: int = 160) -> str:
    lo = max(0, start - reach)
    hi = min(len(text), end + reach)
    chunk = text[lo:hi]
    parts = _SENTENCE_SPLIT_RX.split(chunk)
    target = text[start:end]
    for part in parts:
        if target in part:
            clean = " ".join(part.split()).strip()
            return clean[:200]
    return " ".join(chunk.split()).strip()[:200]


_ATC_CLAUSE_RULES: tuple[tuple[str, str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "oem_maf_required",
        "OEM / Bid-Specific MAF Required",
        re.compile(
            r"(?:"
            r"Bid[- ]Specific\s+(?:OEM\s+)?(?:MAF\b|Manufacturer(?:'s|s)?\s+Authori[sz]ation)"
            r"|Manufacturer(?:'s|s)?\s+Authori[sz]ation\s+(?:Form|Certificate|Letter)"
            r"|\bonly\s+OEM\s+or\s+(?:its\s+|their\s+)?authori[sz]ed\s+"
            r"(?:dealer|partner|distributor|reseller|channel\s+partner)s?\b"
            r")",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:no|not|without|waived|exempt(?:ed)?)\b[^.]{0,40}?"
            r"\b(?:MAF|Manufacturer(?:'s|s)?\s+Authori[sz]ation)"
            r"|(?:MAF|Manufacturer(?:'s|s)?\s+Authori[sz]ation)[^.]{0,40}?"
            r"\b(?:is\s+not|shall\s+not\s+be|not\s+required|not\s+mandatory|optional)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "local_office_required",
        "Local Office / Service Centre Mandate",
        re.compile(
            r"(?:"
            r"\b(?:local|branch|registered|functional)\s+"
            r"(?:service\s+cent(?:re|er)|office)\s+(?:in|at|within)\b[^.]{0,80}?"
            r"\b(?:mandatory|must|shall|required)\b"
            r"|\b(?:bidder|oem|seller|firm|vendor)s?\s+(?:must|shall|should)\s+have\s+"
            r"(?:a\s+|an\s+)?(?:(?:functional|registered|local|dedicated|branch|authorized|authorised)\s+)*"
            r"(?:office|service\s+cent(?:re|er))\s+(?:in|at|within)\b"
            r")",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:no\s+local\s+(?:office|service\s+cent(?:re|er))"
            r"|not\s+(?:be\s+)?(?:mandatory|required))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sample_or_demo_required",
        "Advance Sample / Live Demo Mandate",
        re.compile(
            r"\b(?:advance\s+sample|physical\s+sample|live\s+demonstration|"
            r"working\s+prototype|proof\s+of\s+concept)\b[^.]{0,80}?"
            r"\b(?:mandatory|must\s+be\s+submitted|shall\s+be\s+submitted|"
            r"prior\s+to\s+technical|during\s+technical\s+evaluation)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:not\s+(?:required|mandatory|applicable)|no\s+(?:advance\s+|physical\s+)?sample)\b",
            re.IGNORECASE,
        ),
    ),
)


def detect_atc_clauses(text: str) -> list[dict[str, str]]:
    """Detect high-risk procurement clauses in inline or external ATC text."""
    if not text:
        return []

    findings: list[dict[str, str]] = []
    for flag_id, label, trigger_rx, negate_rx in _ATC_CLAUSE_RULES:
        for match in trigger_rx.finditer(text):
            snippet = _clause_window(text, match.start(), match.end())
            if negate_rx.search(snippet):
                continue
            findings.append(
                {
                    "flag": flag_id,
                    "label": label,
                    "evidence": snippet,
                }
            )
            break
    return findings
