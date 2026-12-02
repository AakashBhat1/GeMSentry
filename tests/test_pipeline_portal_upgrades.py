"""Regression tests for HAL adapter, GePNIC upgrades, external ingest, and fit precision."""

import datetime
import io
import json
import urllib.error
import urllib.parse
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject

import scraper
from gemsentry.analysis import analyze_rfp_pdf
from gemsentry.defaults import DEFAULT_COMPANY_PROFILE, DEFAULT_SCORING_CONFIG
from gemsentry.scoring.fit import compute_fit_score
from gemsentry.sources import ENGINES, HALAdapter, SourceRegistry
from gemsentry.sources.base import BaseAdapter
from gemsentry.sources.gepnic import GePNICAdapter, _is_actionable_closing
from gemsentry.sources.gem import client as gem_client


HAL_TENDERWIZARD_HTML = """
<html><body>
<table class="table-bordered">
  <tr>
    <th>Sl.No</th>
    <th>Division / Department</th>
    <th>Tender No</th>
    <th>Brief Description</th>
    <th>Estimated Cost</th>
    <th>EMD</th>
    <th>Submission Due Date</th>
    <th>Actions</th>
  </tr>
  <tr>
    <td>1</td>
    <td>Aircraft Division Bangalore</td>
    <td>HAL/ADB/AVN/2026/441</td>
    <td>Supply of Airborne Radar Power Supply Unit (LVPSU)</td>
    <td>24,50,000</td>
    <td>49,000</td>
    <td>15-Dec-2030 14:00</td>
    <td><a href="/HAL/freeview/doc_441.pdf">PQ Freeview</a></td>
  </tr>
  <tr>
    <td>2</td>
    <td>Korwa Avionics Division</td>
    <td>HAL/KAD/2026/109</td>
    <td>Painting of Boundary Wall and Civil Repair Works</td>
    <td>8,00,000</td>
    <td>16,000</td>
    <td>18-Dec-2030 15:00</td>
    <td><a href="/HAL/freeview/view?id=109">View</a></td>
  </tr>
</table>
</body></html>
"""


def _make_pdf_with_link(path, uri: str):
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    annot = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Link"),
        NameObject("/Rect"): ArrayObject([FloatObject(0), FloatObject(0), FloatObject(50), FloatObject(50)]),
        NameObject("/A"): DictionaryObject({
            NameObject("/S"): NameObject("/URI"),
            NameObject("/URI"): TextStringObject(uri),
        }),
    })
    page[NameObject("/Annots")] = ArrayObject([annot])
    with open(path, "wb") as fh:
        writer.write(fh)


def test_hal_engine_is_registered_and_enabled_in_sources():
    assert ENGINES["hal"] is HALAdapter
    reg = SourceRegistry()
    by_id = {s["id"]: s for s in reg.get_all_sources()}
    assert by_id["hal_eproc"]["supported"] is True
    assert by_id["hal_eproc"]["enabled"] is True
    assert "hal_eproc" in {a.source_id for a in reg.runnable_adapters()}


def test_hal_adapter_parses_tenderwizard_free_view_and_uses_whole_word_matching():
    adapter = HALAdapter({
        "id": "hal_eproc",
        "name": "HAL e-Procurement Portal",
        "url": "https://eproc.hal-india.co.in/HAL/",
        "engine": "hal",
        "enabled": True,
    })
    # "ai" must NOT match "Painting" or "Repair" via substring!
    ai_hits = adapter.parse_listing(HAL_TENDERWIZARD_HTML, ["ai"])
    assert ai_hits == []

    # Real product match ("radar", "lvpsu")
    hits = adapter.parse_listing(HAL_TENDERWIZARD_HTML, ["radar", "lvpsu"])
    assert len(hits) == 1
    item = hits[0]
    assert item["tender_id"] == "HAL_HAL/ADB/AVN/2026/441"
    assert item["buyer_org"] == "HAL - Aircraft Division Bangalore"
    assert item["est_value"] == 2450000.0
    assert item["emd_amount"] == 49000.0
    assert item["pdf_url"] == "https://eproc.hal-india.co.in/HAL/freeview/doc_441.pdf"
    assert item["matched_keywords"] == ["radar", "lvpsu"]


def test_base_adapter_whole_word_prevents_substring_garbage():
    # Real historical bugs from stored corpus:
    # "ai" in "Paint and Thinner", "Repair", "Maintenance", "Trailer", "SAI"
    # "ev" in "Novtal Lock 7 Levers"
    assert not BaseAdapter.matches_keywords("2nd Rate Contract for Paint and Thinner 2026", ["ai"])
    assert not BaseAdapter.matches_keywords("Procurement of Novtal Lock 7 Levers - 200 Nos.", ["ev"])
    assert not BaseAdapter.matches_keywords("Hiring of 70 feet Flat Bed Articulated Trailer", ["ai"])
    assert BaseAdapter.matches_keywords("AI enabled UAV surveillance system", ["ai", "uav"])
    assert BaseAdapter.matched_keywords("AI enabled UAV surveillance system", ["ai", "uav", "solar"]) == ["ai", "uav"]


def test_gepnic_strips_ephemeral_session_links_and_cleans_ref_brackets():
    html = """
    <table id="table">
      <tr>
        <th>S.No</th><th>e-Published Date</th><th>Bid Submission Closing Date</th>
        <th>Tender Opening Date</th><th>Title and Ref.No./Tender Id</th>
        <th>Organisation Chain</th>
      </tr>
      <tr>
        <td>1</td><td>01-Nov-2030 10:00 AM</td><td>25-Nov-2030 03:00 PM</td>
        <td>26-Nov-2030 03:30 PM</td>
        <td><a href="/nicgep/app?component=%24DirectLink&amp;page=FrontEndListTendersbyDate&amp;service=direct&amp;session=T&amp;sp=Sabc">Procurement of Tactical Drone System] [BG/ES8/2030/991] [2030_BEL_99860_1]</a></td>
        <td>Bharat Electronics Limited||Bengaluru</td>
      </tr>
    </table>
    """
    adapter = GePNICAdapter({
        "id": "bel",
        "name": "BEL eProcurement Portal",
        "url": "https://eprocurebel.co.in/nicgep/app",
        "engine": "gepnic",
    })
    rows = adapter.parse_listing(html, ["drone"])
    assert len(rows) == 1
    r = rows[0]
    assert r["tender_id"] == "2030_BEL_99860_1"
    assert r["title"] == "Procurement of Tactical Drone System"
    assert r["raw_data"]["reference_no"] == "BG/ES8/2030/991"
    assert "session=T" not in r["url"]
    assert "FrontEndLatestActiveTenders" in r["url"]
    assert "session=T" in r["raw_data"]["session_url"]


def test_gepnic_closing_today_does_not_suppress_browser_fallback():
    now = datetime.datetime(2026, 11, 25, 10, 0, 0)
    assert _is_actionable_closing("25-Nov-2026 05:00 PM", now=now) is False
    assert _is_actionable_closing("05-Dec-2026 05:00 PM", now=now) is True

    closing_today_html = """
    <table id="table">
      <tr>
        <th>S.No</th><th>e-Published Date</th><th>Bid Submission Closing Date</th>
        <th>Tender Opening Date</th><th>Title and Ref.No./Tender Id</th><th>Organisation Chain</th>
      </tr>
      <tr>
        <td>1</td><td>01-Nov-2020 10:00 AM</td><td>02-Nov-2020 03:00 PM</td>
        <td>03-Nov-2020 03:30 PM</td>
        <td>Supply of Surveillance Drone [2020_NAVY_1_1]</td><td>Indian Navy</td>
      </tr>
    </table>
    """
    closing_14d_html = """
    <table id="table">
      <tr>
        <th>S.No</th><th>e-Published Date</th><th>Bid Submission Closing Date</th>
        <th>Tender Opening Date</th><th>Title and Ref.No./Tender Id</th><th>Organisation Chain</th>
      </tr>
      <tr>
        <td>1</td><td>01-Nov-2030 10:00 AM</td><td>20-Dec-2030 03:00 PM</td>
        <td>21-Dec-2030 03:30 PM</td>
        <td>Supply of Surveillance Drone [2030_NAVY_2_1]</td><td>Indian Navy</td>
      </tr>
    </table>
    """
    adapter = GePNICAdapter({
        "id": "defproc",
        "name": "Defence eProcurement Portal",
        "url": "https://defproc.gov.in/nicgep/app",
        "engine": "gepnic",
    })
    with patch("gemsentry.sources.gepnic.fetch_html", return_value=closing_today_html), \
         patch.object(adapter, "_browser_fetch", return_value=[closing_14d_html]) as bfetch:
        rows = adapter.fetch_active_tenders(["drone"], max_pages=2)
    assert bfetch.called
    assert [r["tender_id"] for r in rows] == ["2030_NAVY_2_1"]


def test_external_ingest_applies_verdict_and_surfaces_single_keyword_defence_tenders(tmp_path):
    close_str = (datetime.datetime.now() + datetime.timedelta(days=18)).strftime("%d-%b-%Y")
    batch = [
        {
            "source_id": "isro",
            "source_name": "ISRO e-Procurement",
            "tender_id": "IS202600999901",
            "title": "Pulse Power Amplifier (1GHz-4.2 GHz)",
            "buyer_org": "ISRO - SAC Ahmedabad Gujarat",
            "closing_date": close_str,
            "published_date": datetime.datetime.now().strftime("%d-%b-%Y"),
            "url": "https://eproc.isro.gov.in/viewDocumentPT?tenderId=IS202600999901",
            "matched_keywords": ["amplifier"],
        },
        {
            "source_id": "bhel",
            "source_name": "BHEL",
            "tender_id": "BHEL_999999",
            "title": "Sump Pump with Mechanical Seal Assembly",
            "buyer_org": "BHEL Ranipet",
            "closing_date": close_str,
            "published_date": datetime.datetime.now().strftime("%d-%b-%Y"),
            "url": "https://tenders.bhel.com/sump-pump",
            "matched_keywords": [],
        },
    ]
    added = scraper.ingest_external_tenders(
        batch, tenders_dir=str(tmp_path), downloads_dir=str(tmp_path / "downloads")
    )
    assert added == 2
    stored = scraper.load_existing_metadata(str(tmp_path))

    # 1-keyword genuine ISRO tender reaches Review ("Pending Review"), NOT Drop!
    isro_rec = stored["IS202600999901"]
    assert isro_rec["keyword"] == "amplifier"
    assert isro_rec["analysis"]["consignee_state"] == "Gujarat"
    assert isro_rec["analysis"]["recommendation"] == "Review"
    assert isro_rec["status"] == "Pending Review"
    assert isro_rec["domain"] == "electronics_and_electrical"

    # Irrelevant BHEL sump pump gets Drop -> status "Rejected" (not stuck in Pending Review!)
    bhel_rec = stored["BHEL_999999"]
    assert bhel_rec["analysis"]["recommendation"] == "Drop"
    assert bhel_rec["status"] == "Rejected"


def test_service_leases_insurance_and_digitisation_false_positives_are_vetoed():
    cfg = DEFAULT_SCORING_CONFIG
    profile = DEFAULT_COMPANY_PROFILE

    false_positives = [
        (
            "Leasing in of Commercial Properties - Office Space; Wet Lease (maintenance to be borne by lessor);",
            "Leasing in of Commercial Properties - Office Space; Wet Lease; 5 years; Ground Floor; CCTV facility, Electricity back-up; yes",
        ),
        (
            "Aviation Insurance Service - UAVs/Drones; Third-party Insurance; Yearly",
            "Aviation Insurance Service - UAVs/Drones; Third-party Insurance; Yearly",
        ),
        (
            "Scanning and Digitisation Service (Version 2) - 300; MRPL Tender",
            "Scanning and Digitisation Service (Version 2) - 300; upload to server and portal",
        ),
        (
            "Hiring of Warehouse Godown Space; Ground Floor; CCTV facility; UPS backup",
            "Hiring of Warehouse Godown Space; Ground Floor; CCTV facility; UPS backup",
        ),
    ]
    for title, cat in false_positives:
        signals = {"est_value_inr": 1000000, "primary_item": title, "item_category": cat}
        _, fb, bl = compute_fit_score({}, signals, {"verdict": "eligible"}, profile, cfg, card_meta={"title": title})
        rel = next(c["subscore"] for c in fb if c["criterion"] == "relevance")
        assert rel == 0.0 and bl is None, f"False positive survived: {title} -> {rel}, {bl}"

    # Genuine semicolon-delimited GIS survey service MUST stay 1.0!
    gis_title = "GIS related Survey Services - Hectares; Forest; 1:8000; DGPS; SHP, DWG"
    signals = {"est_value_inr": 1000000, "primary_item": gis_title, "item_category": gis_title}
    _, fb, bl = compute_fit_score({}, signals, {"verdict": "eligible"}, profile, cfg, card_meta={"title": gis_title})
    rel = next(c["subscore"] for c in fb if c["criterion"] == "relevance")
    assert rel == 1.0 and bl["id"] == "gis_dgps_survey"


def test_buyer_affinity_whole_word_does_not_match_haldwani_as_hal():
    profile = {**DEFAULT_COMPANY_PROFILE, "buyer_affinity": {"HAL": 0.85, "BEL": 0.8}}
    signals_haldwani = {"buyer_org": "AGE INDEPENDENT R AND D HALDWANI", "primary_item": "Drone", "item_category": "Drone"}
    _, fb_bad, _ = compute_fit_score({}, signals_haldwani, {"verdict": "eligible"}, profile, DEFAULT_SCORING_CONFIG, card_meta={"title": "Drone"})
    aff_bad = next(c for c in fb_bad if c["criterion"] == "buyer_affinity")
    assert aff_bad["subscore"] == DEFAULT_SCORING_CONFIG["fit"]["unknown_buyer_subscore"]

    signals_hal = {"buyer_org": "HAL - Korwa Avionics Division", "primary_item": "Drone", "item_category": "Drone"}
    _, fb_ok, _ = compute_fit_score({}, signals_hal, {"verdict": "eligible"}, profile, DEFAULT_SCORING_CONFIG, card_meta={"title": "Drone"})
    aff_ok = next(c for c in fb_ok if c["criterion"] == "buyer_affinity")
    assert aff_ok["subscore"] == 0.85


def test_prefer_custom_bids_boosts_weak_relevance_custom_rfp():
    title = "Supply and SITC of Data Acquisition Unit"
    signals = {"est_value_inr": 1200000, "primary_item": title, "item_category": title}
    _, fb_cat, _ = compute_fit_score({}, signals, {"verdict": "eligible"}, DEFAULT_COMPANY_PROFILE, DEFAULT_SCORING_CONFIG, card_meta={"title": title, "is_custom_bid": False})
    _, fb_cus, _ = compute_fit_score({}, signals, {"verdict": "eligible"}, DEFAULT_COMPANY_PROFILE, DEFAULT_SCORING_CONFIG, card_meta={"title": title, "is_custom_bid": True})
    rel_cat = next(c["subscore"] for c in fb_cat if c["criterion"] == "relevance")
    rel_cus = next(c["subscore"] for c in fb_cus if c["criterion"] == "relevance")
    assert rel_cat == 0.5
    assert rel_cus == 0.75


def test_pdf_analysis_flags_embedded_buyer_atc_link(tmp_path):
    pdf_path = tmp_path / "custom_bid.pdf"
    _make_pdf_with_link(
        str(pdf_path),
        "https://fulfilment.gem.gov.in/contract/slafds?fileDownloadPath=buyerAtc_9988.pdf",
    )
    analysis = analyze_rfp_pdf(
        str(pdf_path),
        start_date_str="01-11-2030",
        end_date_str="25-11-2030",
        scoring_config=DEFAULT_SCORING_CONFIG,
        company_profile=DEFAULT_COMPANY_PROFILE,
        card_meta={"title": "Surveillance Drone", "is_custom_bid": True},
    )
    assert analysis["has_external_atc"] is True
    assert analysis["annexure_count"] == 1
    assert "atc" in analysis["annexure_kinds"]
    assert any("Buyer ATC document attached" in r for r in analysis["reasons"])


def test_gem_404_on_secondary_subquery_continues_to_remaining_alias_queries():
    genuine = {
        "id": "9911",
        "b_bid_number": ["GEM/2030/B/9911"],
        "bd_category_name": ["Face recognition attendance system"],
        "b_total_quantity": ["2"],
        "final_start_date_sort": ["2030-08-10T08:00:00"],
        "final_end_date_sort": ["2030-08-30T17:00:00"],
    }
    seen_queries = []

    class JsonResp:
        def __init__(self, docs):
            self._docs = docs
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False
        def read(self):
            return json.dumps({"response": {"response": {"docs": self._docs}}}).encode("utf-8")

    def fake_urlopen(req, **_kw):
        form = urllib.parse.parse_qs(req.data.decode("utf-8"))
        q = json.loads(form["payload"][0])["param"]["searchBid"]
        seen_queries.append(q)
        if len(seen_queries) == 1:
            return JsonResp([])
        if len(seen_queries) == 2:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        return JsonResp([genuine])

    with patch("gemsentry.sources.gem.client.urllib.request.urlopen", fake_urlopen):
        out = gem_client.fetch_keyword_bids_api("facial recognition", "", "", max_pages=1)
    assert len(seen_queries) >= 3
    assert [t["bid_no"] for t in out] == ["GEM/2030/B/9911"]


def test_download_pdf_http_retries_transient_500(tmp_path, monkeypatch):
    calls = []
    dest = tmp_path / "bid.pdf"

    class PdfResp:
        headers = {"Content-Type": "application/pdf"}
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False
        def read(self):
            return b"%PDF-1.4 valid pdf body"

    def flaky_urlopen(req, **_kw):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, None)
        return PdfResp()

    monkeypatch.setattr(gem_client, "_urlopen", flaky_urlopen)
    monkeypatch.setattr(gem_client.time, "sleep", lambda _s: None)
    ok = gem_client.download_pdf_http("https://bidplus.gem.gov.in/showbidDocument/12345", str(dest), "c=1")
    assert ok is True
    assert len(calls) == 2
    assert dest.read_bytes().startswith(b"%PDF")


def _write_minimal_text_pdf(path, lines: list[str]) -> None:
    """Write a valid single-page PDF 1.4 containing selectable Type1 Helvetica text."""
    def _esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    ops = ["BT", "/F1 11 Tf", "36 740 Td", "16 TL"]
    for idx, line in enumerate(lines):
        if idx == 0:
            ops.append(f"({_esc(line)}) Tj")
        else:
            ops.append(f"T* ({_esc(line)}) Tj")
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
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream\nendobj\n"
        ),
    ]

    buf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    with open(path, "wb") as fh:
        fh.write(buf)


def test_dpsu_gepnic_portals_enabled_and_runnable_in_registry():
    reg = SourceRegistry()
    by_id = {s["id"]: s for s in reg.get_all_sources()}
    runnable = {a.source_id for a in reg.runnable_adapters()}
    for dpsu_id in ("mdl", "grse", "gsl", "hsl", "midhani", "beml"):
        assert dpsu_id in by_id, f"Missing DPSU portal {dpsu_id}"
        assert by_id[dpsu_id]["enabled"] is True
        assert by_id[dpsu_id]["supported"] is True
        assert dpsu_id in runnable


def test_active_preset_main_and_buyer_affinity_boost_defence_and_dpsu_rfps():
    cfg = scraper.load_scoring_config()
    prof = scraper.load_company_profile()

    assert prof["active_preset"] == "main"
    assert prof["value_preference"]["sweet_min_inr"] == 500000
    assert prof["value_preference"]["sweet_max_inr"] is None
    assert cfg["fit"]["weights"]["buyer_affinity"] >= 0.5
    line_ids = {b["id"] for b in prof["business_lines"]}
    assert "indigenisation" in line_ids
    # Buyer affinities live in the gitignored company_profile.local.json, so
    # set the ones this test needs instead of depending on that file.
    prof = {**prof, "buyer_affinity": {**(prof.get("buyer_affinity") or {}), "ISRO": 0.9, "URSC": 0.9}}

    # A ₹45L Counter-Drone RFP from ISRO / MDL scores full value_fit=1.0 and
    # outranks an identical unmapped municipal tender on Fit!
    signals_dpsu = {
        "est_value_inr": 4500000,
        "primary_item": "Counter Drone Detection System",
        "item_category": "Counter Drone Detection System",
        "buyer_org": "URSC Bengaluru",
        "consignee_state": "Haryana",
    }
    fit_dpsu, fb_dpsu, bl_dpsu = compute_fit_score(
        {}, signals_dpsu, {"verdict": "eligible"}, prof, cfg,
        card_meta={"title": "Counter Drone Detection System", "source_id": "isro"},
    )
    signals_muni = {**signals_dpsu, "buyer_org": "NAGAR PALIKA PARISHAD"}
    fit_muni, _, _ = compute_fit_score(
        {}, signals_muni, {"verdict": "eligible"}, prof, cfg,
        card_meta={"title": "Counter Drone Detection System", "source_id": "gem"},
    )
    val_sub = next(c["subscore"] for c in fb_dpsu if c["criterion"] == "value_fit")
    buy_sub = next(c["subscore"] for c in fb_dpsu if c["criterion"] == "buyer_affinity")
    assert val_sub == 1.0
    assert buy_sub == 0.9
    assert bl_dpsu["id"] == "drone"
    assert fit_dpsu > fit_muni


def test_pruned_keywords_remove_bare_noise_and_keep_compound_precision_terms():
    kws_lower = {k.lower() for k in scraper.load_keywords()}
    pruned_bare = {
        "repair", "repairing", "design", "development", "mechanical",
        "panels", "panel", "lighting", "lights", "pump", "security", "power",
    }
    assert kws_lower.isdisjoint(pruned_bare), f"Bare noise keywords survived: {kws_lower & pruned_bare}"

    expected_compounds = {
        "anti drone", "counter drone", "drone detection", "rpas",
        "thermal imaging", "indigenisation", "import substitution",
        "pcb repair", "avionics repair", "power supply repair",
        "embedded design", "control panel", "perimeter security",
    }
    assert expected_compounds.issubset(kws_lower)


def test_external_buyer_atc_pdf_is_parsed_for_turnover_relaxation_and_maf_clauses(tmp_path):
    bid_dir = tmp_path / "GEM_2030_B_998877"
    annex_dir = bid_dir / "annexures"
    annex_dir.mkdir(parents=True)

    wrapper_pdf = bid_dir / "GEM_2030_B_998877.pdf"
    _make_pdf_with_link(
        str(wrapper_pdf),
        "https://fulfilment.gem.gov.in/contract/slafds?fileDownloadPath=buyerAtc_7788.pdf",
    )

    atc_pdf = annex_dir / "buyerAtc_7788.pdf"
    _write_minimal_text_pdf(
        str(atc_pdf),
        [
            "Buyer Added Bid Specific Terms and Conditions",
            "Minimum Average Annual Turnover of the bidder: 80 Lakh",
            "No relaxation in experience and turnover criteria shall be allowed to Startups and MSEs.",
            "Bid-Specific Manufacturer Authorization Form (MAF) from OEM is mandatory.",
            "The bidder must have a functional local service centre in Maharashtra.",
        ],
    )

    profile = {
        **DEFAULT_COMPANY_PROFILE,
        "eligibility": {
            **DEFAULT_COMPANY_PROFILE["eligibility"],
            "annual_turnover_inr": 1800000,
            "years_experience": 6,
            "registrations": {"mse_udyam": True, "startup_dpiit": True},
            "turnover_waivable_by_exemption": True,
        },
    }
    analysis = analyze_rfp_pdf(
        str(wrapper_pdf),
        start_date_str="01-11-2030",
        end_date_str="25-11-2030",
        scoring_config=DEFAULT_SCORING_CONFIG,
        company_profile=profile,
        card_meta={"title": "Custom Bid for Counter Drone Radar System", "is_custom_bid": True},
    )

    assert analysis["annexures_parsed"] == ["buyerAtc_7788.pdf"]
    assert analysis["rfp_min_turnover_inr"] == 8000000
    assert analysis["eligibility"]["verdict"] == "turnover_gap"
    assert "oem_maf_required" in analysis["atc_flags"]
    assert "local_office_required" in analysis["atc_flags"]
    reasons_joined = " ".join(analysis["reasons"])
    assert "Parsed 1 external annexure PDF(s): buyerAtc_7788.pdf." in reasons_joined
    assert "Buyer ATC document attached as external link; verify" not in reasons_joined
