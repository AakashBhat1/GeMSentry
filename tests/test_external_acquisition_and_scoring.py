"""Tests for external portal PDF/HTML detail acquisition, NIT fallback parsers,
DefProc/GePNIC rich-title scoring, SSRF guards, and BDL/RailTel adapters."""

from __future__ import annotations

import datetime
from unittest.mock import patch

import scraper
from gemsentry.analysis import analyze_from_card
from gemsentry.defaults import DEFAULT_COMPANY_PROFILE, DEFAULT_SCORING_CONFIG
from gemsentry.parsing.fields import (
    parse_emd_amount,
    parse_emd_required,
    parse_epbg_percentage,
    parse_epbg_required,
    parse_prebid_required,
)
from gemsentry.parsing.relaxation import detect_nit_mse_emd_exemption
from gemsentry.parsing.signals import parse_estimated_bid_value, parse_min_turnover
from gemsentry.parsing.title_signals import extract_title_signals
from gemsentry.sources.attribution import build_host_index
from gemsentry.sources.bhel import BHELAdapter, parse_bhel_detail_html
from gemsentry.sources.gepnic import GePNICAdapter, apply_gepnic_detail, parse_gepnic_detail_html
from gemsentry.sources.hal import HALAdapter
from gemsentry.sources.http import download_external_pdf, is_allowed_portal_url
from gemsentry.sources.isro import ISROAdapter
from gemsentry.sources.public_portals import BDLAdapter, RailTelAdapter
from gemsentry.sources.registry import ENGINES, SourceRegistry


def _write_minimal_text_pdf(path, lines: list[str]) -> None:
    def _esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    ops = ["BT", "/F1 11 Tf", "36 740 Td", "16 TL"]
    for idx, line in enumerate(lines):
        ops.append(f"({_esc(line)}) Tj" if idx == 0 else f"T* ({_esc(line)}) Tj")
    ops.append("ET")
    stream_bytes = ("\n".join(ops) + "\n").encode("latin-1", errors="replace")

    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii") + stream_bytes + b"endstream\nendobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    with open(path, "wb") as fh:
        fh.write(buf)


def test_ireps_and_idex_remain_blocked_while_bdl_and_railtel_are_registered():
    reg = SourceRegistry()
    by_id = {s["id"]: s for s in reg.get_all_sources()}
    runnable = {a.source_id for a in reg.runnable_adapters()}

    # Strictly blocked CAPTCHA portals
    assert by_id["ireps"]["enabled"] is False
    assert by_id["idex"]["enabled"] is False
    assert "ireps" not in runnable
    assert "idex" not in runnable

    # Updated BDL & RailTel adapters
    assert ENGINES["bdl"] is BDLAdapter
    assert ENGINES["railtel"] is RailTelAdapter
    assert by_id["bdl"]["enabled"] is True
    assert by_id["railtel"]["enabled"] is True
    assert "railtel.enivida.com" in by_id["railtel"]["url"]
    assert "bdltenders.abcprocure.com" in by_id["bdl"]["url"]


def test_isro_and_bhel_expose_public_pdf_urls_and_detail_enrichment():
    isro_html = """
    <table id="tenderListTable">
      <tr><th>No</th><th>Centre</th><th>Desc</th><th>Close</th><th>Open</th><th>Act</th></tr>
      <tr>
        <td>IS2030001122</td><td>URSC</td><td>Spaceborne LVPSU Power Supply Unit</td>
        <td>25-Dec-2030 14:30</td><td>25-Dec-2030 15:00</td>
        <td><a href="/viewDocumentPT?tenderId=IS2030001122">Tender Document View</a></td>
      </tr>
    </table>
    """
    isro = ISROAdapter({"id": "isro", "name": "ISRO", "url": "https://eproc.isro.gov.in/", "engine": "isro"})
    rows = isro.parse_listing(isro_html, ["lvpsu"])
    assert len(rows) == 1
    assert rows[0]["pdf_url"] == "https://eproc.isro.gov.in/viewDocumentPT?tenderId=IS2030001122"

    bhel_detail_html = """
    <html><body>
      <div>Estimated Cost : Rs. 18.50 Lakhs | Earnest Money Deposit (EMD) : Rs. 37,000</div>
      <a href="/sites/default/files/NIT_180563_Robotic.pdf">Download NIT PDF</a>
    </body></html>
    """
    detail = parse_bhel_detail_html(bhel_detail_html, base_url="https://tenders.bhel.com/supply-robotic")
    assert detail["pdf_url"] == "https://tenders.bhel.com/sites/default/files/NIT_180563_Robotic.pdf"
    assert detail["est_value"] == 1850000.0
    assert detail["emd_amount"] == 37000.0


def test_bhel_pagination_and_bdl_railtel_table_parsing():
    bhel_page0 = """
    <table class="views-table">
      <tr><th>NIT</th><th>Desc</th><th>Unit</th><th>Opening</th></tr>
      <tr><td>101</td><td><a href="/nit-101">Supply of Solar Inverter</a></td><td>BHEL SBD</td><td>20-Dec-2030 05:00 PM</td></tr>
    </table>
    <ul class="pager"><li class="pager-next"><a href="?page=1">next</a></li></ul>
    """
    bhel_page1 = """
    <table class="views-table">
      <tr><th>NIT</th><th>Desc</th><th>Unit</th><th>Opening</th></tr>
      <tr><td>102</td><td><a href="/nit-102">Supply of Drone Telemetry Unit</a></td><td>BHEL EDN</td><td>22-Dec-2030 05:00 PM</td></tr>
    </table>
    """
    detail_html = '<html><body>EMD : Nil <a href="/files/nit102.pdf">NIT</a></body></html>'

    def fake_fetch(url, **_kw):
        if "page=1" in url:
            return bhel_page1
        if url.endswith("/nit-101") or url.endswith("/nit-102"):
            return detail_html
        return bhel_page0

    bhel = BHELAdapter({"id": "bhel", "name": "BHEL", "url": "https://tenders.bhel.com/tenders", "engine": "bhel"})
    with patch("gemsentry.sources.bhel.fetch_html", side_effect=fake_fetch):
        items = bhel.fetch_active_tenders(["solar", "drone"], max_pages=2)
    assert [i["tender_id"] for i in items] == ["BHEL_101", "BHEL_102"]
    assert items[0]["pdf_url"] == "https://tenders.bhel.com/files/nit102.pdf"
    assert items[0]["raw_data"]["emd_verified"] is True

    bdl_html = """
    <table>
      <tr><th>Tender No</th><th>Division</th><th>Brief Description</th><th>EMD</th><th>Due Date</th></tr>
      <tr>
        <td>BDL/KBU/2030/77</td><td>Kanchanbagh</td>
        <td><a href="/doc/77.pdf">Indigenisation of Seeker Telemetry Power Supply</a></td>
        <td>Nil</td><td>28-Dec-2030 15:00</td>
      </tr>
    </table>
    """
    bdl = BDLAdapter({"id": "bdl", "name": "BDL", "url": "https://bdltenders.abcprocure.com/", "engine": "bdl"})
    bdl_hits = bdl.parse_listing(bdl_html, ["indigenisation", "telemetry"])
    assert len(bdl_hits) == 1
    assert bdl_hits[0]["tender_id"] == "BDL_BDL/KBU/2030/77"
    assert bdl_hits[0]["pdf_url"] == "https://bdltenders.abcprocure.com/doc/77.pdf"
    assert bdl_hits[0]["raw_data"]["emd_exemption"] == "yes"

    # CAPTCHA gate without table stops cleanly
    railtel = RailTelAdapter({"id": "railtel", "name": "RailTel", "url": "https://railtel.enivida.com/", "engine": "railtel"})
    assert railtel._is_gated_without_table("<html><body>Please enter CAPTCHA verification code</body></html>") is True


def test_gepnic_detail_html_parser_extracts_value_emd_exemption_and_scope():
    gepnic_detail_html = """
    <html><body>
      <table class="tablebg">
        <tr>
          <td class="td_caption">Tender Value in ₹</td>
          <td class="td_field">48,50,000</td>
          <td class="td_caption">Product Category</td>
          <td class="td_field">Aviation Electronics</td>
        </tr>
        <tr>
          <td class="td_caption">EMD Amount in ₹</td>
          <td class="td_field">97,000</td>
          <td class="td_caption">EMD Exemption Allowed</td>
          <td class="td_field">Yes</td>
        </tr>
        <tr>
          <td class="td_caption">Work Description</td>
          <td class="td_field">Indigenous development of Airborne Radar Power Supply Unit (28V DC, Part No: NAV/PSU/441)</td>
        </tr>
        <tr>
          <td class="td_caption">Pre Bid Meeting</td>
          <td class="td_field">NA</td>
          <td class="td_caption">Location</td>
          <td class="td_field">Bengaluru Karnataka</td>
        </tr>
      </table>
    </body></html>
    """
    parsed = parse_gepnic_detail_html(gepnic_detail_html)
    assert parsed["est_value"] == 4850000.0
    assert parsed["emd_amount"] == 97000.0
    assert parsed["emd_exemption"] == "yes"
    assert parsed["emd_verified"] is True
    assert parsed["pre_bid_required"] == "no"
    assert "Bengaluru Karnataka" in parsed["location"]

    adapter = GePNICAdapter({"id": "defproc", "name": "DefProc", "url": "https://defproc.gov.in/nicgep/app", "engine": "gepnic"})
    item = adapter.normalize_tender(
        tender_id="2030_IAF_9001_1",
        title="Indigenous Development of Airborne Unit",
        buyer_org="Indian Air Force",
        closing_date="28-Dec-2030 03:00 PM",
    )
    apply_gepnic_detail(item, parsed)
    assert item["est_value"] == 4850000.0
    assert item["emd_amount"] == 97000.0
    assert item["raw_data"]["emd_exemption"] == "yes"


def test_rich_title_signals_and_external_emd_scoring_promote_qualified_defproc_and_hal_bids():
    title = "Indigenisation and Prototype Development of Airborne LVPSU Power Supply (28V DC, 1.5 kW, Part No: HAL-AVN-8821) - Qty 06 Nos"
    tsig = extract_title_signals(title)
    assert "indigenisation" in tsig["intents"]
    assert "design_dev" in tsig["intents"]
    assert "Airborne" in tsig["platform_tags"]
    assert any("28V DC" in s for s in tsig["technical_specs"])
    assert "HAL-AVN-8821" in tsig["part_numbers"]
    assert tsig["quantity_hint"] == "06"
    assert tsig["has_high_value_defence_intent"] is True

    close_str = (datetime.datetime.now() + datetime.timedelta(days=20)).strftime("%d-%b-%Y")
    pub_str = datetime.datetime.now().strftime("%d-%b-%Y")
    profile = {
        **DEFAULT_COMPANY_PROFILE,
        "buyer_affinity": {"INDIAN AIR FORCE": 1.0, "HAL": 0.85, "DEFENCE": 0.8},
    }

    tender_rec = {
        "bid_no": "2030_IAF_9001_1",
        "title": title,
        "department": "Indian Air Force || Bengaluru Karnataka",
        "start_date": pub_str,
        "end_date": close_str,
        "est_value_inr": 4850000,
        "emd_amount": 97000,
        "source_id": "defproc",
        "source_name": "Defence eProcurement Portal",
        "raw_data": {
            "emd_verified": True,
            "emd_exemption": "yes",
            "pre_bid_required": "no",
            "location": "Bengaluru Karnataka",
        },
    }
    analysis = analyze_from_card(tender_rec, DEFAULT_SCORING_CONFIG, profile)
    assert analysis["analysis_status"] == "detail_html"
    assert analysis["emd_verified"] is True
    assert analysis["score"] is not None and analysis["score"] >= 85
    assert analysis["fit_score"] >= 80
    assert analysis["recommendation"] == "Pursue"

    # Also verify HALAdapter EMD column survives external_tender_to_record & ingest_external_tenders
    hal_html = """
    <table class="table-bordered">
      <tr><th>Sl</th><th>Division</th><th>Tender No</th><th>Brief Description</th><th>Estimated Cost</th><th>EMD</th><th>Submission Due Date</th></tr>
      <tr>
        <td>1</td><td>Korwa Avionics Division</td><td>HAL/KAD/2030/88</td>
        <td>Indigenisation of Airborne Radar LVPSU Power Supply (28V DC)</td>
        <td>24,50,000</td><td>49,000</td><td>25-Dec-2030 15:00</td>
      </tr>
    </table>
    """
    hal = HALAdapter({"id": "hal_eproc", "name": "HAL e-Procurement", "url": "https://eproc.hal-india.co.in/HAL/", "engine": "hal"})
    hal_rows = hal.parse_listing(hal_html, ["lvpsu"])
    assert len(hal_rows) == 1
    hal_rec = scraper.ingest_external_tenders.__globals__["external_tender_to_record"](hal_rows[0])
    assert hal_rec["emd_amount"] == 49000
    hal_an = analyze_from_card(hal_rec, DEFAULT_SCORING_CONFIG, profile)
    assert hal_an["emd_verified"] is True
    assert hal_an["recommendation"] == "Pursue"


def test_nit_fallback_pdf_parsers_and_external_pdf_ingest(tmp_path, monkeypatch):
    nit_text = (
        "HINDUSTAN AERONAUTICS LIMITED - TENDER NOTICE\n"
        "Estimated Tender Cost: Rs. 32.00 Lakhs\n"
        "Earnest Money Deposit (EMD): Rs. 64,000\n"
        "MSEs and Startups are exempted from payment of EMD on submission of Udyam certificate.\n"
        "Average Annual Financial Turnover (For 3 Years): 25 Lakhs\n"
        "Performance Bank Guarantee (PBG): 3% of contract value\n"
        "Pre-Bid Meeting: Not Applicable\n"
    )
    assert parse_emd_required(nit_text) == "yes"
    assert parse_emd_amount(nit_text) == 64000
    assert parse_epbg_required(nit_text) == "yes"
    assert parse_epbg_percentage(nit_text) == 3.0
    assert parse_prebid_required(nit_text) == "no"
    assert parse_estimated_bid_value(nit_text) == 3200000
    assert parse_min_turnover(nit_text)["value"] == 2500000
    assert detect_nit_mse_emd_exemption(nit_text) is True

    # End-to-end external PDF download & analysis during ingest_external_tenders(fetch_pdfs=True)
    sample_pdf = tmp_path / "isro_sample.pdf"
    _write_minimal_text_pdf(
        str(sample_pdf),
        [
            "ISRO URSC PUBLIC TENDER DOCUMENT",
            "Estimated Cost: Rs. 15 Lakhs",
            "Earnest Money Deposit (EMD): Nil",
            "Performance Bank Guarantee: 3%",
            "Pre-Bid Meeting: No",
        ],
    )
    pdf_bytes = sample_pdf.read_bytes()

    class _FakePdfResp:
        status = 200
        headers = {"Content-Type": "application/pdf"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, _n=-1):
            return pdf_bytes

    from gemsentry.sources import http as sources_http
    monkeypatch.setattr(sources_http, "_urlopen", lambda req, **_kw: _FakePdfResp())

    close_str = (datetime.datetime.now() + datetime.timedelta(days=21)).strftime("%d-%b-%Y")
    batch = [
        {
            "source_id": "isro",
            "source_name": "ISRO e-Procurement",
            "tender_id": "IS203000778801",
            "title": "Supply of Spaceborne LVPSU Power Supply Unit",
            "buyer_org": "ISRO - URSC Bengaluru Karnataka",
            "closing_date": close_str,
            "published_date": datetime.datetime.now().strftime("%d-%b-%Y"),
            "url": "https://eproc.isro.gov.in/viewDocumentPT?tenderId=IS203000778801",
            "pdf_url": "https://eproc.isro.gov.in/viewDocumentPT?tenderId=IS203000778801",
            "matched_keywords": ["lvpsu", "power supply"],
        }
    ]
    ws_dir = tmp_path / "ws"
    dl_dir = ws_dir / "downloads"
    added = scraper.ingest_external_tenders(
        batch, tenders_dir=str(ws_dir), downloads_dir=str(dl_dir), fetch_pdfs=True
    )
    assert added == 1
    stored = scraper.load_existing_metadata(str(ws_dir))
    rec = stored["IS203000778801"]
    assert rec["downloaded"] is True
    assert rec["analysis"]["analysis_status"] == "ok"
    assert rec["analysis"]["emd_status"] == "No EMD Required (OK)"
    assert rec["analysis"]["recommendation"] == "Pursue"
    assert rec["status"] == "Shortlisted"


def test_ssrf_and_magic_byte_guards_block_untrusted_hosts_and_html_interstitials(tmp_path, monkeypatch):
    host_idx = build_host_index([{"id": "isro", "name": "ISRO", "url": "https://eproc.isro.gov.in/"}])
    assert is_allowed_portal_url("https://eproc.isro.gov.in/viewDocumentPT?tenderId=1", host_idx) is True
    assert is_allowed_portal_url("http://127.0.0.1:5000/secret.pdf", host_idx) is False
    assert is_allowed_portal_url("https://169.254.169.254/latest/meta-data", host_idx) is False
    assert is_allowed_portal_url("https://evil.example.com/doc.pdf", host_idx) is False
    assert is_allowed_portal_url("file:///etc/passwd", host_idx) is False

    dest = tmp_path / "out.pdf"
    assert download_external_pdf("http://127.0.0.1/x.pdf", str(dest), host_idx) is False

    # HTML CAPTCHA page masquerading as application/pdf is rejected
    class _HtmlResp:
        status = 200
        headers = {"Content-Type": "application/pdf"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, _n=-1):
            return b"<html><body>Enter Captcha to Download</body></html>"

    from gemsentry.sources import http as sources_http
    monkeypatch.setattr(sources_http, "_urlopen", lambda req, **_kw: _HtmlResp())
    assert download_external_pdf(
        "https://eproc.isro.gov.in/viewDocumentPT?tenderId=9", str(dest), host_idx, allowed_root=str(tmp_path)
    ) is False
    assert not dest.exists()
