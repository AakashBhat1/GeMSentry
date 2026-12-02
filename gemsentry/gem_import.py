"""Import GeM bid PDFs that the user downloaded in their own browser.

This is GeMSentry's only way of getting GeM tenders (see
``gemsentry.sources.gem.policy``). The upload is a single PDF or a ZIP of
PDFs. Each bid document is identified from its own header, saved into the
workspace like a scraped bid, and analysed with the same pipeline. No network
request is made.

Matching rules for a ZIP:
* a PDF with a GeM bid header (bid number + "Bid End Date/Time") is a bid;
* any other PDF is an annexure: it goes to the bid whose number it mentions,
  otherwise to the only bid in the same folder; if neither applies it is
  reported as skipped, never guessed.

Member names are used only to group files by folder and for the annexure's
own file name (sanitised); every path written is computed by this module, so
a hostile archive cannot write outside the workspace.
"""

from __future__ import annotations

import datetime
import hashlib
import io
import os
import pathlib
import re
import tempfile
import zipfile
from dataclasses import dataclass, field

import nlp_classifier
import paths
from gemsentry.analysis import analyze_from_card
from gemsentry.config_store import load_scoring_config
from gemsentry.constants import logger
from gemsentry.crm.annexures import sanitize_filename as sanitize_annexure_name
from gemsentry.parsing.gem_bid_header import GemBidHeader, parse_gem_bid_header
from gemsentry.pdf_text import extract_text
from gemsentry.pipeline import analyze_downloaded_pdfs
from gemsentry.profile import get_active_workspace, load_company_profile, workspace_paths
from gemsentry.scoring.dates import evaluate_date_window
from gemsentry.sources.gem.client import gem_document_url
from gemsentry.storage import auto_export_summary, load_existing_metadata, save_metadata
from gemsentry.textutils import get_date_folder_name, sanitize_filename, today_iso

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
MAX_PDF_BYTES = 50 * 1024 * 1024
# Every unpacked PDF is held in memory until the import job ends, so this
# bounds the job's memory. A typical day's 16-bid ZIP unpacks to ~3 MB.
MAX_TOTAL_UNCOMPRESSED_BYTES = 300 * 1024 * 1024
MAX_ZIP_MEMBERS = 1000
HEADER_PAGES = 3

PDF_MAGIC = b"%PDF-"
_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06")
_IGNORED_PREFIXES = ("__MACOSX/",)
# Member names reach the log and the dashboard: drop control characters so a
# name cannot forge log lines.
_CONTROL_CHARS_RX = re.compile(r"[\x00-\x1F\x7F]")
GEM_SOURCE_NAME = "Government e-Marketplace (GeM)"


class GemImportError(ValueError):
    """The upload as a whole cannot be imported; the message is user-facing."""


@dataclass(frozen=True)
class UploadedPdf:
    folder: str
    name: str
    data: bytes

    @property
    def display_name(self) -> str:
        return f"{self.folder}/{self.name}" if self.folder else self.name


@dataclass
class ImportReport:
    new_bids: list[str] = field(default_factory=list)
    updated_bids: list[str] = field(default_factory=list)
    annexures_attached: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"GeM import: {len(self.new_bids)} new bid(s), {len(self.updated_bids)} updated, "
            f"{self.annexures_attached} annexure(s) attached, {len(self.skipped)} file(s) skipped."
        ]
        lines += [f"  skipped {name}: {reason}" for name, reason in self.skipped]
        return "\n".join(lines)


# --- Reading the upload -------------------------------------------------------

def read_gem_upload(filename: str, data: bytes) -> tuple[list[UploadedPdf], list[tuple[str, str]]]:
    """Validate an uploaded ``.zip`` or ``.pdf`` and return its PDFs plus skipped files."""
    if not data:
        raise GemImportError("The uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise GemImportError(f"Upload exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")

    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".pdf":
        if not data.startswith(PDF_MAGIC):
            raise GemImportError("The uploaded file is not a PDF (missing %PDF header).")
        name = _CONTROL_CHARS_RX.sub("", os.path.basename(filename))
        return [UploadedPdf(folder="", name=name, data=bytes(data))], []
    if ext != ".zip":
        raise GemImportError("Upload a .zip of GeM bid PDFs or a single .pdf.")
    if not data.startswith(_ZIP_MAGICS):
        raise GemImportError("The uploaded file is not a valid ZIP archive.")

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return _read_zip_members(archive)
    except zipfile.BadZipFile as exc:
        raise GemImportError(f"The uploaded file is not a valid ZIP archive: {exc}") from exc


def _read_zip_members(archive: zipfile.ZipFile) -> tuple[list[UploadedPdf], list[tuple[str, str]]]:
    members = [i for i in archive.infolist() if not i.is_dir()]
    if len(members) > MAX_ZIP_MEMBERS:
        raise GemImportError(f"The ZIP has more than {MAX_ZIP_MEMBERS} files.")
    if sum(max(0, i.file_size) for i in members) > MAX_TOTAL_UNCOMPRESSED_BYTES:
        raise GemImportError("The ZIP is too large when unpacked.")

    pdfs: list[UploadedPdf] = []
    skipped: list[tuple[str, str]] = []
    unpacked = 0
    for info in members:
        member = _CONTROL_CHARS_RX.sub("", info.filename.replace("\\", "/"))
        if member.startswith(_IGNORED_PREFIXES):
            continue
        posix = pathlib.PurePosixPath(member)
        if posix.name.startswith("."):
            continue
        if posix.suffix.lower() != ".pdf":
            skipped.append((member, "not a PDF file"))
            continue
        if info.flag_bits & 0x1:
            raise GemImportError("The ZIP is password-protected; zip the PDFs without a password.")
        if info.file_size > MAX_PDF_BYTES:
            skipped.append((member, f"larger than {MAX_PDF_BYTES // (1024 * 1024)} MB"))
            continue

        with archive.open(info) as handle:
            # Read at most one byte past the limit: the declared size in the
            # central directory is not trusted.
            body = handle.read(MAX_PDF_BYTES + 1)
        unpacked += len(body)
        if unpacked > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise GemImportError("The ZIP is too large when unpacked.")
        if len(body) > MAX_PDF_BYTES:
            skipped.append((member, f"larger than {MAX_PDF_BYTES // (1024 * 1024)} MB"))
            continue
        if not body.startswith(PDF_MAGIC):
            skipped.append((member, "not a PDF (missing %PDF header)"))
            continue
        folder = str(posix.parent) if str(posix.parent) != "." else ""
        pdfs.append(UploadedPdf(folder=folder, name=posix.name, data=body))
    return pdfs, skipped


# --- Classifying documents ----------------------------------------------------

@dataclass(frozen=True)
class _Classified:
    pdf: UploadedPdf
    header: GemBidHeader | None

    @property
    def is_bid(self) -> bool:
        return self.header is not None and self.header.end_date is not None


def _classify(pdfs: list[UploadedPdf], staging_dir: str, report: ImportReport) -> list[_Classified]:
    classified = []
    for index, pdf in enumerate(pdfs):
        staged = os.path.join(staging_dir, f"{index}.pdf")
        with open(staged, "wb") as handle:
            handle.write(pdf.data)
        try:
            text = extract_text(staged, max_pages=HEADER_PAGES, use_cache=False)
        except Exception as exc:
            logger.warning("GeM import: could not read %s: %s", pdf.display_name, exc)
            report.skipped.append((pdf.display_name, f"unreadable PDF ({type(exc).__name__})"))
            continue
        classified.append(_Classified(pdf=pdf, header=parse_gem_bid_header(text)))
    return classified


def _end_datetime(item: _Classified) -> datetime.datetime:
    try:
        return datetime.datetime.strptime(item.header.end_date, "%d-%m-%Y %H:%M:%S")
    except (TypeError, ValueError):
        return datetime.datetime.min


def _pick_later(first: _Classified, second: _Classified) -> tuple[_Classified, _Classified]:
    """Return (kept, dropped). A corrigendum can extend the end date, so the
    copy closing later wins; on a tie the first one seen is kept."""
    if _end_datetime(second) > _end_datetime(first):
        return second, first
    return first, second


def _assign_annexures(
    bids: dict[str, _Classified], others: list[_Classified], report: ImportReport
) -> dict[str, list[UploadedPdf]]:
    bids_by_folder: dict[str, list[str]] = {}
    for bid_no, item in bids.items():
        bids_by_folder.setdefault(item.pdf.folder, []).append(bid_no)

    annexures: dict[str, list[UploadedPdf]] = {}
    for item in others:
        mentioned = item.header.bid_no if item.header else None
        folder_bids = bids_by_folder.get(item.pdf.folder, [])
        if mentioned in bids:
            owner = mentioned
        elif mentioned:
            report.skipped.append((
                item.pdf.display_name,
                f"refers to {mentioned}, which is not in this upload; "
                "import it together with that bid's PDF",
            ))
            continue
        elif len(folder_bids) == 1:
            owner = folder_bids[0]
        else:
            report.skipped.append((
                item.pdf.display_name,
                "not a GeM bid document, and no single bid PDF in its folder to attach it to",
            ))
            continue
        annexures.setdefault(owner, []).append(item.pdf)
    return annexures


# --- Writing records ----------------------------------------------------------

def _new_record(header: GemBidHeader) -> dict:
    title = header.item_category or header.bid_no
    return {
        "bid_no": header.bid_no,
        "title": title,
        "primary_item": title.split(",", 1)[0].strip(),
        "item_category": header.item_category or "",
        "quantity": str(header.total_quantity) if header.total_quantity is not None else "N/A",
        "department": header.department_line or "N/A",
        "est_value_inr": None,
        "start_date": header.dated or "N/A",
        "end_date": header.end_date or "N/A",
        "pdf_url": gem_document_url(header.bid_no),
        "source_id": "gem",
        "source_name": GEM_SOURCE_NAME,
        "keyword": "manual import",
        "import_source": "manual",
        "downloaded": False,
        "local_pdf_path": "",
        "first_seen": today_iso(),
        "status": "Pending Review",
        "status_source": "auto",
        "analysis": None,
    }


def _refresh_from_header(record: dict, header: GemBidHeader) -> dict:
    """The document is the authority: a corrigendum can move the end date."""
    updates = {
        "end_date": header.end_date,
        "start_date": header.dated,
        "department": header.department_line,
        "item_category": header.item_category,
    }
    if record.get("title") in (None, "", "N/A") and header.item_category:
        updates["title"] = header.item_category
    if header.total_quantity is not None:
        updates["quantity"] = str(header.total_quantity)
    return {
        **record,
        **{k: v for k, v in updates.items() if v},
        "import_source": "manual",
    }


def _inside(root: str, candidate: str) -> bool:
    root_abs, cand_abs = os.path.abspath(root), os.path.abspath(candidate)
    try:
        return os.path.commonpath([root_abs, cand_abs]) == root_abs
    except ValueError:  # different drives on Windows
        return False


def _bid_pdf_path(record: dict, downloads_dir: str) -> str:
    """Reuse the bid's existing folder when it has one, else lay out a new one."""
    sanitized = sanitize_filename(record["bid_no"])
    current = record.get("local_pdf_path") or ""
    if current:
        current_abs = current if os.path.isabs(current) else os.path.join(paths.ROOT, current)
        if _inside(downloads_dir, current_abs):
            return os.path.join(os.path.dirname(current_abs), f"{sanitized}.pdf")
    domain = record.get("domain") or "uncategorized_general"
    return os.path.join(downloads_dir, domain, get_date_folder_name(), sanitized, f"{sanitized}.pdf")


def _write_annexures(bid_dir: str, files: list[UploadedPdf]) -> int:
    annex_dir = os.path.join(bid_dir, "annexures")
    os.makedirs(annex_dir, exist_ok=True)
    written = 0
    for pdf in files:
        name = sanitize_annexure_name(pdf.name)
        target = os.path.join(annex_dir, name)
        stem, ext = os.path.splitext(name)
        counter = 1
        while os.path.exists(target):
            with open(target, "rb") as handle:
                if hashlib.sha256(handle.read()).digest() == hashlib.sha256(pdf.data).digest():
                    break
            counter += 1
            target = os.path.join(annex_dir, f"{stem}_{counter}{ext}")
        else:
            with open(target, "wb") as handle:
                handle.write(pdf.data)
            written += 1
    return written


def import_gem_pdfs(
    pdfs: list[UploadedPdf],
    tenders_dir: str | None = None,
    downloads_dir: str | None = None,
    analysis_workers: int = 0,
    skipped: list[tuple[str, str]] | None = None,
) -> ImportReport:
    """Turn uploaded GeM PDFs into analysed tender records in the active workspace."""
    report = ImportReport(skipped=list(skipped or []))
    company_profile = load_company_profile()
    scoring_cfg = load_scoring_config()
    if tenders_dir is None or downloads_dir is None:
        tenders_dir, downloads_dir = workspace_paths(get_active_workspace(company_profile))
    os.makedirs(downloads_dir, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="gemsentry-import-") as staging:
        classified = _classify(pdfs, staging, report)

    bids: dict[str, _Classified] = {}
    others: list[_Classified] = []
    for item in classified:
        if not item.is_bid:
            others.append(item)
        elif item.header.bid_no not in bids:
            bids[item.header.bid_no] = item
        else:
            kept, dropped = _pick_later(bids[item.header.bid_no], item)
            bids[item.header.bid_no] = kept
            reason = (
                f"older copy of {kept.header.bid_no} (kept the one closing later)"
                if kept is item
                else f"duplicate of {kept.header.bid_no} (already in this upload)"
            )
            report.skipped.append((dropped.pdf.display_name, reason))
    annexures = _assign_annexures(bids, others, report)

    records = load_existing_metadata(tenders_dir)
    jobs = []
    for bid_no, item in bids.items():
        existing = records.get(bid_no)
        record = _refresh_from_header(existing, item.header) if existing else _new_record(item.header)
        if not record.get("domain"):
            nlp = nlp_classifier.classify_tender(record)
            record = {**record, "domain": nlp["domain"], "nlp_category": nlp["domain_label"]}

        pdf_path = _bid_pdf_path(record, downloads_dir)
        os.makedirs(os.path.dirname(pdf_path), exist_ok=True)
        with open(pdf_path, "wb") as handle:
            handle.write(item.pdf.data)
        report.annexures_attached += _write_annexures(os.path.dirname(pdf_path), annexures.get(bid_no, []))

        record = {**record, "downloaded": True, "local_pdf_path": paths.repo_relative(pdf_path)}
        records[bid_no] = record
        (report.updated_bids if existing else report.new_bids).append(bid_no)
        date_info = evaluate_date_window(record.get("start_date"), record.get("end_date"), scoring_cfg)
        jobs.append((record, pdf_path, date_info))

    if jobs:
        # analyze_downloaded_pdfs applies each verdict onto the record dicts in
        # ``records`` (the job holds the same object), keeping manual pins.
        analyze_downloaded_pdfs(jobs, scoring_cfg, company_profile, workers=analysis_workers)
        for record, _path, _date in jobs:
            if record.get("analysis") is None:
                record["analysis"] = analyze_from_card(record, scoring_cfg, company_profile)
        save_metadata(list(records.values()), tenders_dir)
        auto_export_summary(tenders_dir, downloads_dir)

    logger.info("%s", report.summary())
    return report
