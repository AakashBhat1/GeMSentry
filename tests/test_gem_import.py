"""Manual GeM import: ZIP/PDF validation, bid/annexure matching, record creation."""

import datetime
import io
import os
import zipfile

import pytest

from gemsentry import gem_import
from gemsentry.gem_import import GemImportError, import_gem_pdfs, read_gem_upload
from gemsentry.storage import load_existing_metadata


def make_text_pdf(text: str) -> bytes:
    """Smallest valid one-page PDF whose text pypdf can extract."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 8 Tf 10 800 Td ({escaped}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def bid_pdf(bid_no: str, item: str = "Industrial Drone With Thermal Payload", days_left: int = 20) -> bytes:
    now = datetime.datetime.now()
    end = (now + datetime.timedelta(days=days_left)).strftime("%d-%m-%Y")
    dated = now.strftime("%d-%m-%Y")
    return make_text_pdf(
        f"Bid Details /Bid End Date/Time {end} 15:00:00 /Ministry/State Name Ministry Of Defence "
        f"/Department Name Department Of Military Affairs /Organisation Name Indian Army "
        f"/Total Quantity 4 /Item Category {item} GeMARPTS "
        f"Bid Number : {bid_no} Dated : {dated}"
    )


def make_zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    tenders_dir = tmp_path / "tenders"
    downloads_dir = tmp_path / "downloads"
    tenders_dir.mkdir()
    downloads_dir.mkdir()
    # Keep the test hermetic: no Excel export and no process pool.
    monkeypatch.setattr(gem_import, "auto_export_summary", lambda *_a, **_k: None)
    return str(tenders_dir), str(downloads_dir)


# --- read_gem_upload: archive validation -------------------------------------

def test_single_pdf_upload_is_accepted():
    pdfs, skipped = read_gem_upload("GeM-Bidding-1.pdf", bid_pdf("GEM/2026/B/1"))

    assert len(pdfs) == 1 and pdfs[0].name == "GeM-Bidding-1.pdf" and pdfs[0].folder == ""
    assert skipped == []


def test_zip_keeps_folders_and_reports_non_pdfs():
    data = make_zip({
        "bid1/GeM-Bidding-1.pdf": bid_pdf("GEM/2026/B/1"),
        "bid1/notes.txt": b"hello",
        "__MACOSX/bid1/._GeM-Bidding-1.pdf": b"junk",
        "bid1/": b"",
    })

    pdfs, skipped = read_gem_upload("bids.zip", data)

    assert [(p.folder, p.name) for p in pdfs] == [("bid1", "GeM-Bidding-1.pdf")]
    assert [s[0] for s in skipped] == ["bid1/notes.txt"]


def test_file_named_pdf_without_pdf_bytes_is_skipped():
    pdfs, skipped = read_gem_upload("x.zip", make_zip({"fake.pdf": b"<html>login</html>"}))

    assert pdfs == []
    assert skipped == [("fake.pdf", "not a PDF (missing %PDF header)")]


@pytest.mark.parametrize("name, data, message", [
    ("bids.rar", b"Rar!", "Upload a .zip of GeM bid PDFs or a single .pdf"),
    ("bids.zip", b"not a zip", "not a valid ZIP"),
    ("bid.pdf", b"<html>", "not a PDF"),
    ("bids.zip", b"", "empty"),
])
def test_bad_uploads_are_rejected(name, data, message):
    with pytest.raises(GemImportError, match=message):
        read_gem_upload(name, data)


def test_zip_member_paths_never_reach_the_filesystem(workspace):
    tenders_dir, downloads_dir = workspace
    data = make_zip({"../../evil/GeM.pdf": bid_pdf("GEM/2026/B/77")})

    pdfs, _ = read_gem_upload("x.zip", data)
    import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    record = load_existing_metadata(tenders_dir)["GEM/2026/B/77"]
    saved = os.path.abspath(os.path.join(gem_import.paths.ROOT, record["local_pdf_path"]))
    assert os.path.commonpath([saved, os.path.abspath(downloads_dir)]) == os.path.abspath(downloads_dir)
    assert os.path.basename(saved) == "GEM_2026_B_77.pdf"


def test_too_many_members_rejected(monkeypatch):
    monkeypatch.setattr(gem_import, "MAX_ZIP_MEMBERS", 2)
    data = make_zip({f"{i}.pdf": bid_pdf(f"GEM/2026/B/{i}") for i in range(3)})

    with pytest.raises(GemImportError, match="more than 2 files"):
        read_gem_upload("x.zip", data)


def test_oversized_uncompressed_payload_rejected(monkeypatch):
    monkeypatch.setattr(gem_import, "MAX_TOTAL_UNCOMPRESSED_BYTES", 1000)
    data = make_zip({"a.pdf": b"%PDF-1.4" + b"0" * 5000})

    with pytest.raises(GemImportError, match="too large when unpacked"):
        read_gem_upload("x.zip", data)


# --- import_gem_pdfs: records, annexures, analysis ---------------------------

def test_import_creates_analyzed_gem_record(workspace):
    tenders_dir, downloads_dir = workspace
    pdfs, _ = read_gem_upload("bid.pdf", bid_pdf("GEM/2026/B/9000001"))

    report = import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    assert report.new_bids == ["GEM/2026/B/9000001"]
    record = load_existing_metadata(tenders_dir)["GEM/2026/B/9000001"]
    assert record["source_id"] == "gem"
    assert record["title"] == "Industrial Drone With Thermal Payload"
    assert record["department"] == "Ministry Of Defence | Department Of Military Affairs | Indian Army"
    assert record["downloaded"] is True
    assert record["analysis"] is not None
    assert record["pdf_url"].startswith("https://bidplus.gem.gov.in/showbidDocument/")
    assert record["import_source"] == "manual"


def test_annexures_follow_their_bid_by_folder_and_by_bid_number(workspace):
    tenders_dir, downloads_dir = workspace
    data = make_zip({
        "a/GeM-Bidding-1.pdf": bid_pdf("GEM/2026/B/1"),
        "a/ATC.pdf": make_text_pdf("Additional terms and conditions for buyer"),
        "b/GeM-Bidding-2.pdf": bid_pdf("GEM/2026/B/2"),
        "loose/tech_spec.pdf": make_text_pdf("Technical specification for GEM/2026/B/2"),
        "loose/orphan.pdf": make_text_pdf("Unrelated circular"),
    })
    pdfs, _ = read_gem_upload("x.zip", data)

    report = import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    assert sorted(report.new_bids) == ["GEM/2026/B/1", "GEM/2026/B/2"]
    assert report.annexures_attached == 2
    assert [s[0] for s in report.skipped] == ["loose/orphan.pdf"]
    records = load_existing_metadata(tenders_dir)
    for bid_no, annex in (("GEM/2026/B/1", "ATC.pdf"), ("GEM/2026/B/2", "tech_spec.pdf")):
        bid_pdf_path = os.path.join(gem_import.paths.ROOT, records[bid_no]["local_pdf_path"])
        annex_dir = os.path.join(os.path.dirname(bid_pdf_path), "annexures")
        assert os.listdir(annex_dir) == [annex]


def test_folder_with_two_bids_does_not_guess_annexure_owner(workspace):
    tenders_dir, downloads_dir = workspace
    data = make_zip({
        "GeM-Bidding-1.pdf": bid_pdf("GEM/2026/B/1"),
        "GeM-Bidding-2.pdf": bid_pdf("GEM/2026/B/2"),
        "spec.pdf": make_text_pdf("Specification sheet"),
    })
    pdfs, _ = read_gem_upload("x.zip", data)

    report = import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    assert report.annexures_attached == 0
    assert report.skipped == [(
        "spec.pdf",
        "not a GeM bid document, and no single bid PDF in its folder to attach it to",
    )]


def test_reimport_updates_existing_record_and_keeps_manual_status(workspace):
    tenders_dir, downloads_dir = workspace
    pdfs, _ = read_gem_upload("bid.pdf", bid_pdf("GEM/2026/B/5"))
    import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)
    from gemsentry.storage import update_record
    update_record("GEM/2026/B/5", {"status": "Shortlisted", "status_source": "manual"}, tenders_dir)

    pdfs, _ = read_gem_upload("bid.pdf", bid_pdf("GEM/2026/B/5", days_left=30))
    report = import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    assert report.new_bids == [] and report.updated_bids == ["GEM/2026/B/5"]
    record = load_existing_metadata(tenders_dir)["GEM/2026/B/5"]
    assert record["status"] == "Shortlisted"
    expected_end = (datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%d-%m-%Y")
    assert record["end_date"].startswith(expected_end)


def test_duplicate_bid_in_one_upload_is_imported_once(workspace):
    tenders_dir, downloads_dir = workspace
    data = make_zip({"x/a.pdf": bid_pdf("GEM/2026/B/8"), "y/b.pdf": bid_pdf("GEM/2026/B/8")})
    pdfs, _ = read_gem_upload("x.zip", data)

    report = import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    assert report.new_bids == ["GEM/2026/B/8"]
    assert report.skipped == [("y/b.pdf", "duplicate of GEM/2026/B/8 (already in this upload)")]


def test_import_makes_no_network_requests(workspace, monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("manual import must not touch the network")

    import socket
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    tenders_dir, downloads_dir = workspace
    pdfs, _ = read_gem_upload("bid.pdf", bid_pdf("GEM/2026/B/10"))

    report = import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    assert report.new_bids == ["GEM/2026/B/10"]


def test_report_summary_lists_counts_and_skips():
    report = gem_import.ImportReport(
        new_bids=["GEM/2026/B/1"], updated_bids=[], annexures_attached=2,
        skipped=[("x.pdf", "not a PDF")],
    )

    text = report.summary()

    assert "1 new" in text and "0 updated" in text and "2 annexure" in text
    assert "x.pdf: not a PDF" in text


# --- review follow-ups -------------------------------------------------------

def test_external_pdf_downloader_never_requests_gem(tmp_path, monkeypatch):
    from gemsentry.sources import http as portal_http

    def refuse(*_a, **_k):
        raise AssertionError("no request may reach gem.gov.in")

    monkeypatch.setattr(portal_http.urllib.request, "build_opener", refuse)
    host_index = {"gem.gov.in": ("gem", "GeM"), "cppp.gov.in": ("cppp", "CPPP")}

    for url in (
        "https://bidplus.gem.gov.in/showbidDocument/123",
        "https://gem.gov.in/doc.pdf",
        "https://GEM.GOV.IN./doc.pdf",
    ):
        assert portal_http.is_allowed_portal_url(url, host_index) is False
        assert portal_http.download_external_pdf(url, str(tmp_path / "x.pdf"), host_index) is False
    assert portal_http.is_allowed_portal_url("https://notgem.gov.in/a.pdf", {"notgem.gov.in": ("x", "X")})
    assert portal_http.is_allowed_portal_url("https://cppp.gov.in/a.pdf", host_index)


def test_annexure_naming_a_bid_outside_the_upload_is_not_given_to_another_bid(workspace):
    tenders_dir, downloads_dir = workspace
    data = make_zip({
        "GeM-Bidding-222.pdf": bid_pdf("GEM/2026/B/222"),
        "atc.pdf": make_text_pdf("Buyer ATC for GEM/2026/B/111"),
    })
    pdfs, _ = read_gem_upload("x.zip", data)

    report = import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    assert report.annexures_attached == 0
    assert report.skipped == [(
        "atc.pdf",
        "refers to GEM/2026/B/111, which is not in this upload; import it together with that bid's PDF",
    )]


def test_duplicate_bid_keeps_the_copy_with_the_later_end_date(workspace):
    tenders_dir, downloads_dir = workspace
    data = make_zip({
        "orig/a.pdf": bid_pdf("GEM/2026/B/9", days_left=10),
        "corr/b.pdf": bid_pdf("GEM/2026/B/9", days_left=25),
    })
    pdfs, _ = read_gem_upload("x.zip", data)

    report = import_gem_pdfs(pdfs, tenders_dir=tenders_dir, downloads_dir=downloads_dir, analysis_workers=1)

    expected_end = (datetime.datetime.now() + datetime.timedelta(days=25)).strftime("%d-%m-%Y")
    assert load_existing_metadata(tenders_dir)["GEM/2026/B/9"]["end_date"].startswith(expected_end)
    assert report.skipped == [("orig/a.pdf", "older copy of GEM/2026/B/9 (kept the one closing later)")]


def test_control_characters_in_member_names_are_stripped():
    data = make_zip({"evil\nFAKE LOG LINE.txt": b"x"})

    _pdfs, skipped = read_gem_upload("x.zip", data)

    assert skipped == [("evilFAKE LOG LINE.txt", "not a PDF file")]


def test_inside_handles_paths_on_different_drives():
    assert gem_import._inside("C:/root", "D:/elsewhere/x.pdf") is False
