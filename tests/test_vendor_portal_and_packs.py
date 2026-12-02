"""End-to-end unit & security tests for Confidential Vendor Portal, Dylog Mapping,
3-Layer Multi-Order Embedded Link Deduplication, Headless Antigravity Extractor,
and Office Dell AI Shortlist Sync.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import zipfile

import openpyxl
import pytest
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject

import paths
from gemsentry import storage
from gemsentry.crm.agy_extractor import (
    AgyExtractionError,
    AgyPacer,
    AgyPackResult,
    extract_vendor_pack_with_agy,
)
from gemsentry.crm.auth_service import CRMAuthService
from gemsentry.crm.repository import CRMRepository
from gemsentry.crm.service import CRMService
from gemsentry.crm.vendor_pack import (
    build_or_refresh_vendor_pack,
    collect_and_dedupe_pack_files,
    make_ref_code,
)
from app import app


def _make_pdf_bytes(text_hint: str = "Spec", links: list[str] | None = None) -> bytes:
    """Create a valid PDF in memory with optional URI link annotations."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    # Store text_hint in PDF metadata Subject so byte hashes differ when desired
    writer.add_metadata({"/Title": text_hint})
    if links:
        annots = ArrayObject()
        for idx, url in enumerate(links):
            annot = DictionaryObject({
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Link"),
                NameObject("/Rect"): ArrayObject([
                    FloatObject(50),
                    FloatObject(700 - idx * 20),
                    FloatObject(250),
                    FloatObject(715 - idx * 20),
                ]),
                NameObject("/A"): DictionaryObject({
                    NameObject("/S"): NameObject("/URI"),
                    NameObject("/URI"): TextStringObject(url),
                }),
            })
            annots.append(writer._add_object(annot))
        page[NameObject("/Annots")] = annots
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    buf = io.BytesIO()
    body_xml = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/></Types>'
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def _make_xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BOQ"
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


@pytest.fixture()
def isolated_vendor_env(tmp_path, monkeypatch):
    tenders_dir = tmp_path / "tenders"
    downloads_dir = tenders_dir / "downloads"
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    for d in (tenders_dir, downloads_dir, data_dir, config_dir):
        d.mkdir(parents=True, exist_ok=True)

    crm_db = str(data_dir / "crm.db")
    server_cfg = str(config_dir / "server_config.json")
    master_tok = "test-admin-master-token-999999"
    cfg_dict = {"auth_token": master_tok, "host": "127.0.0.1", "port": 5000, "tenders_dir": str(tenders_dir), "logs_dir": ""}
    with open(server_cfg, "w", encoding="utf-8") as fh:
        json.dump(cfg_dict, fh)

    monkeypatch.setattr(paths, "TENDERS_DIR", str(tenders_dir))
    monkeypatch.setattr(paths, "DOWNLOADS_DIR", str(downloads_dir))
    monkeypatch.setattr(paths, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(paths, "SERVER_CONFIG_PATH", server_cfg)
    monkeypatch.setattr(paths, "load_server_config", lambda: dict(cfg_dict))

    repo = CRMRepository(db_path=crm_db)
    svc = CRMService(repo=repo)
    svc.ensure_initialized(run_migration=False)

    auth_svc = CRMAuthService(repo=repo)
    auth_svc.upsert_user_account({
        "username": "dylog",
        "display_name": "Rajiv Mittal (CEO, Dylog ITES)",
        "role": "vendor",
        "company_id": "rajiv_mital",
        "password": "DylogPassword123!",
        "is_active": 1,
    })
    dylog_user, dylog_tok = auth_svc.authenticate("dylog", "DylogPassword123!", cfg=cfg_dict)
    assert dylog_user is not None and dylog_tok

    import gemsentry.crm as crm_pkg
    import gemsentry.web.auth as web_auth_mod
    import gemsentry.web.context as web_ctx_mod
    import gemsentry.web.crm as web_crm_mod

    monkeypatch.setattr(crm_pkg, "crm_service", svc)
    monkeypatch.setattr(web_crm_mod, "crm_service", svc)
    monkeypatch.setattr(web_crm_mod, "crm_auth_service", auth_svc)
    monkeypatch.setattr(web_auth_mod, "crm_auth_service", auth_svc)
    monkeypatch.setattr(web_ctx_mod, "crm_auth_service", auth_svc)

    # Seed 3 scraped tenders in metadata.db (2 drone, 1 power_supply)
    bid_short = "GEM/2026/B/7700001"
    bid_other_drone = "GEM/2026/B/7700002"
    bid_power = "GEM/2026/B/7700003"

    pdf1 = downloads_dir / "GEM_2026_B_7700001.pdf"
    pdf2 = downloads_dir / "GEM_2026_B_7700002.pdf"
    pdf1.write_bytes(_make_pdf_bytes("Drone Shortlisted RFP"))
    pdf2.write_bytes(_make_pdf_bytes("Drone Scraped RFP"))

    now = datetime.datetime.now()
    start_s = (now - datetime.timedelta(days=5)).strftime("%d-%m-%Y")
    end_short = f"{(now + datetime.timedelta(days=20)).strftime('%d-%m-%Y')} 03:00 PM"
    end_other = f"{(now + datetime.timedelta(days=24)).strftime('%d-%m-%Y')} 05:00 PM"
    end_power = f"{(now + datetime.timedelta(days=27)).strftime('%d-%m-%Y')} 04:00 PM"

    tenders_seed = [
        {
            "bid_no": bid_short,
            "title": "Hexacopter Surveillance Drone with Thermal Payload GEM/2026/B/7700001",
            "department": "Ministry of Defence, Department of Military Affairs",
            "quantity": "6",
            "start_date": start_s,
            "end_date": end_short,
            "status": "Shortlisted",
            "pdf_url": "https://bidplus.gem.gov.in/showbidDocument/7700001",
            "local_pdf_path": str(pdf1),
            "analysis": {
                "recommendation": "Pursue",
                "score": 84,
                "fit_score": 88,
                "priority_score": 86,
                "buyer_org": "Indian Army Northern Command",
                "buyer_dept": "Ministry of Defence",
                "consignee_state": "Jammu & Kashmir",
                "emd_amount": 120000,
                "est_value_inr": 4000000,
                "est_value_estimated": True,  # EMD-derived estimate!
                "business_line": {"id": "drone", "label": "Drone / UAV"},
            },
        },
        {
            "bid_no": bid_other_drone,
            "title": "Agricultural Spraying Quadcopter UAV",
            "department": "Ministry of Agriculture & Farmers Welfare",
            "quantity": "2",
            "start_date": start_s,
            "end_date": end_other,
            "status": "Pending Review",
            "pdf_url": "https://bidplus.gem.gov.in/showbidDocument/7700002",
            "local_pdf_path": str(pdf2),
            "analysis": {
                "recommendation": "Review",
                "score": 61,
                "buyer_org": "ICAR Research Complex",
                "consignee_state": "Haryana",
                "emd_amount": 50000,
                "est_value_inr": 1850000,
                "est_value_estimated": False,
                "business_line": {"id": "drone", "label": "Drone / UAV"},
            },
        },
        {
            "bid_no": bid_power,
            "title": "100 kVA Online UPS System",
            "department": "Ministry of Railways",
            "quantity": "4",
            "start_date": start_s,
            "end_date": end_power,
            "status": "Shortlisted",
            "analysis": {
                "recommendation": "Pursue",
                "business_line": {"id": "power_supply", "label": "Power Supply"},
            },
        },
    ]
    storage.save_metadata(tenders_seed, str(tenders_dir))

    app.config["TESTING"] = True
    return {
        "client": app.test_client(),
        "repo": repo,
        "svc": svc,
        "tenders_dir": tenders_dir,
        "downloads_dir": downloads_dir,
        "admin_headers": {"Authorization": f"Bearer {master_tok}"},
        "dylog_headers": {"Authorization": f"Bearer {dylog_tok}"},
        "bid_short": bid_short,
        "bid_other_drone": bid_other_drone,
        "bid_power": bid_power,
    }


def test_dylog_rajiv_mittal_company_and_user_seeded(isolated_vendor_env):
    repo: CRMRepository = isolated_vendor_env["repo"]
    comp = repo.get_company("rajiv_mital")
    assert comp is not None
    assert comp["name"] == "Dylog ITES"
    assert comp["disk_folder"] == "rajiv mital"
    assert comp["auto_business_line"] == "drone"
    assert comp["confidential_mode"] == 1

    dylog_user = repo.get_user_by_username("dylog")
    assert dylog_user is not None
    assert dylog_user["company_id"] == "rajiv_mital"
    assert dylog_user["role"] == "vendor"
    assert repo.get_user_by_username("rajiv_mital") is None


def test_user_password_update_rename_collision_and_login_placeholder(isolated_vendor_env):
    from pathlib import Path
    client = isolated_vendor_env["client"]
    admin_h = isolated_vendor_env["admin_headers"]

    # 1. Public login page must NEVER leak partner/internal usernames in placeholder
    html = Path(paths.DASHBOARD_PATH).read_text(encoding="utf-8") if hasattr(paths, "DASHBOARD_PATH") else ""
    for leaked in ("hanmars", "rajiv_tyagi", "watchdogs", "rajiv_mital"):
        assert leaked not in html.lower()

    # 2. Updating display_name WITHOUT sending password must preserve existing password!
    dylog_row = isolated_vendor_env["repo"].get_user_by_username("dylog")
    r_edit = client.post(
        "/api/crm/users",
        headers=admin_h,
        json={
            "id": dylog_row["id"],
            "username": "dylog",
            "display_name": "Dylog ITES Pvt. Ltd.",
            "role": "vendor",
            "company_id": "rajiv_mital",
            "is_active": 1,
        },
    )
    assert r_edit.status_code == 200
    assert r_edit.get_json()["user"]["has_password"] is True

    # Verify Dylog's password still authenticates!
    r_login = client.post("/api/auth/verify", json={"username": "dylog", "password": "DylogPassword123!"})
    assert r_login.status_code == 200 and r_login.get_json()["valid"] is True

    # 3. Renaming another user onto an already-configured username returns 400 (never 500!)
    hanmars_row = isolated_vendor_env["repo"].get_user_by_username("hanmars")
    r_conflict = client.post(
        "/api/crm/users",
        headers=admin_h,
        json={
            "id": hanmars_row["id"],
            "username": "dylog",
            "display_name": "Collision Attempt",
            "role": "vendor",
            "company_id": "hanmars",
        },
    )
    assert r_conflict.status_code == 400
    assert "already in use" in r_conflict.get_json()["error"].lower()


def test_multi_order_embedded_link_three_layer_deduplication(tmp_path, monkeypatch):
    """Repeated multi-order URLs, identical SHA-256 files, and wrapper docs with identical
    normalized text must collapse to 1 file each, while distinct specs/BOQs/ATC stay intact.
    """
    tenders_root = tmp_path / "tenders"
    tenders_root.mkdir()

    spec_url = "https://bidplus.gem.gov.in/bidding/bid/showCatalogue/SPEC_ORDER_A"
    spec_dup_url = "https://bidplus.gem.gov.in/bidding/bid/showCatalogue/SPEC_ORDER_B_SAME_TEXT"
    boq_url = "https://fulfilment.gem.gov.in/contract/boq_schedule_items.xlsx"
    atc_url = "https://bidplus.gem.gov.in/resources/upload/shared_doc/atc_GEM_2026_B_7700001_terms.pdf"

    # Simulate 6 orders in RFP: spec_url repeated 5 times + spec_dup_url + boq_url + atc_url
    rfp_pdf = tenders_root / "downloads" / "GEM_2026_B_7700001.pdf"
    rfp_pdf.parent.mkdir(parents=True, exist_ok=True)
    rfp_pdf.write_bytes(
        _make_pdf_bytes(
            "Main RFP",
            links=[spec_url] * 5 + [spec_dup_url, boq_url, atc_url],
        )
    )

    spec_doc_a = _make_docx_bytes([
        "GEM/2026/B/7700001 Order Schedule 1",
        "Endurance: Minimum 45 minutes hover at sea level with EO/IR payload.",
        "Wind Resistance: Up to 12 m/s sustained.",
    ])
    # Different file bytes (different timestamp/bid header), IDENTICAL normalized spec text!
    spec_doc_b = _make_docx_bytes([
        "GEM/2026/B/7700001 2026-11-28",
        "Order Schedule 1",
        "Endurance: Minimum 45 minutes hover at sea level with EO/IR payload.",
        "Wind Resistance: Up to 12 m/s sustained.",
    ])
    assert spec_doc_a != spec_doc_b

    boq_bytes = _make_xlsx_bytes([
        ["Sl No", "Item Description", "Qty", "UoM"],
        [1, "Hexacopter UAV Frame & Flight Controller", 6, "Nos"],
        [2, "Rugged Ground Control Station", 6, "Nos"],
    ])
    atc_docx_bytes = _make_docx_bytes([
        "Buyer Added Bid Specific Terms and Conditions",
        "1. Comprehensive Warranty: 3 Years onsite support.",
        "2. Field flight demonstration required within 15 days of technical opening.",
    ])

    def fake_download(links, dest_dir, **_kwargs):
        saved = []
        payload_by_url = {
            spec_url: ("Order1_GEM_2026_B_7700001_Spec.docx", "tech_spec", spec_doc_a),
            spec_dup_url: ("Order2_GEM_2026_B_7700001_Spec.docx", "tech_spec", spec_doc_b),
            boq_url: ("MultiOrder_BOQ_Schedule.xlsx", "boq", boq_bytes),
            atc_url: ("Buyer_ATC_GEM_2026_B_7700001.docx", "atc", atc_docx_bytes),
        }
        for lnk in links:
            u = lnk["url"]
            if u not in payload_by_url:
                continue
            fname, kind, raw = payload_by_url[u]
            out_p = os.path.join(dest_dir, fname)
            with open(out_p, "wb") as f:
                f.write(raw)
            saved.append({
                "filename": fname,
                "original_filename": fname,
                "abs_path": out_p,
                "file_kind": kind,
                "source_url": u,
            })
        return saved, []

    monkeypatch.setattr("gemsentry.crm.vendor_pack.download_gem_annexures", fake_download)

    bid_no = "GEM/2026/B/7700001"
    ref_code = make_ref_code(bid_no)
    unique_files, warns = collect_and_dedupe_pack_files(
        bid_no, ref_code, str(rfp_pdf), str(tenders_root), allow_network_download=True
    )

    # 8 raw links (5x spec_url + 1x spec_dup_url + 1x boq + 1x atc) MUST collapse to 3 unique files!
    assert len(unique_files) == 3
    by_kind = {f["file_kind"]: f for f in unique_files}
    assert set(by_kind.keys()) == {"tech_spec", "boq", "atc"}

    # 5 URL repeats + 1 text-fingerprint duplicate = duplicate_count of 6 on tech_spec!
    assert by_kind["tech_spec"]["duplicate_count"] == 6
    assert "contains_bid_no" in by_kind["tech_spec"]["leak_flags"]
    assert any("Collapsed duplicate multi-order document" in w for w in warns)

    # Clean vendor filenames MUST NOT contain the GeM Bid Number!
    for f in unique_files:
        assert "7700001" not in f["clean_filename"]
        assert "GEM" not in f["clean_filename"].upper()


def test_headless_agy_extractor_cli_flags_schema_and_redaction(tmp_path, monkeypatch):
    """Verify headless Antigravity CLI uses stream-json (no bare -p), gemini-4-hydrogen-high,
    strict zero-tool settings, useG1Credits guard, and strips bid IDs & turnover/EMD gates.
    """
    monkeypatch.setattr("gemsentry.crm.agy_extractor.credits_overage_enabled", lambda *_a, **_kw: False)
    monkeypatch.setattr("gemsentry.crm.agy_extractor.resolve_agy_binary", lambda: r"C:\mock\agy.cmd")

    captured_cmd: list[str] = []
    captured_stdin: list[str] = []

    class DummyProc:
        returncode = 0
        stderr = ""

        def __init__(self, stdout_text: str):
            self.stdout = stdout_text

    def fake_run(cmd, **kwargs):
        captured_cmd.extend(cmd)
        captured_stdin.append(kwargs.get("input", ""))
        structured = {
            "summary_brief": "Supply of 6 Hexacopter Drones under GEM/2026/B/7700001 for high-altitude reconnaissance.",
            "scope_items": [{"item": "Hexacopter UAV", "quantity": "6 Nos", "notes": "With EO/IR gimbal"}],
            "technical_specs": [
                {"parameter": "Flight Endurance", "requirement": ">= 45 minutes"},
                {"parameter": "Minimum Average Annual Turnover", "requirement": "200 Lakh"},  # Must be stripped!
            ],
            "atc_terms": [
                {"topic": "Warranty", "detail": "2 years comprehensive warranty and spares support."},
                {"topic": "EMD", "detail": "EMD Amount Rs 1,20,000 required."},  # Must be stripped!
            ],
            "warranty_summary": "2 years onsite warranty.",
            "delivery_summary": "45 days from contract placement.",
            "attachments": [
                {
                    "doc_index": 1,
                    "clean_label": "Hexacopter_Technical_Specification",
                    "summary": "Detailed airframe & payload parameters",
                    "keep_for_vendor": True,
                    "contains_bid_no_or_turnover": False,
                }
            ],
        }
        stream_line = json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "structured_output": structured},
        })
        return DummyProc(stream_line + "\n")

    pacer = AgyPacer(ledger_path=str(tmp_path / "pacer.json"), min_gap_s=0.0, jitter_s=0.0)
    res = extract_vendor_pack_with_agy(
        [{"doc_index": 0, "kind": "rfp_body", "label": "RFP", "text": "Technical Specifications: Endurance >= 45 min"}],
        pacer=pacer,
        runner=fake_run,
    )

    assert isinstance(res, AgyPackResult)
    assert "-p" not in captured_cmd
    assert "--input-format" in captured_cmd and "stream-json" in captured_cmd
    assert "--output-format" in captured_cmd
    assert "gemini-4-hydrogen-high" in captured_cmd
    assert "--json-schema" in captured_cmd
    assert json.loads(captured_stdin[0])["event"] == "user"

    # Bid number redacted from brief; financial turnover & EMD clauses stripped!
    assert "7700001" not in res.output["summary_brief"]
    assert len(res.output["technical_specs"]) == 1
    assert res.output["technical_specs"][0]["parameter"] == "Flight Endurance"
    assert len(res.output["atc_terms"]) == 1
    assert res.output["atc_terms"][0]["topic"] == "Warranty"


def test_agy_extractor_aborts_if_g1_credits_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr("gemsentry.crm.agy_extractor.resolve_agy_binary", lambda: r"C:\mock\agy.cmd")
    monkeypatch.setattr("gemsentry.crm.agy_extractor.credits_overage_enabled", lambda *_a, **_kw: True)
    pacer = AgyPacer(ledger_path=str(tmp_path / "pacer.json"), min_gap_s=0.0, jitter_s=0.0)
    with pytest.raises(AgyExtractionError, match="useG1Credits"):
        extract_vendor_pack_with_agy(
            [{"doc_index": 0, "kind": "rfp_body", "label": "RFP", "text": "Drone spec"}],
            pacer=pacer,
        )


def test_two_window_vendor_feed_privacy_and_dell_shortlist_sync(isolated_vendor_env):
    client = isolated_vendor_env["client"]
    dylog_h = isolated_vendor_env["dylog_headers"]
    admin_h = isolated_vendor_env["admin_headers"]
    bid_short = isolated_vendor_env["bid_short"]
    bid_other = isolated_vendor_env["bid_other_drone"]
    bid_power = isolated_vendor_env["bid_power"]

    # 1. Window = "scraped" shows BOTH drone tenders (not power_supply!), with ZERO bid_no or EMD!
    r_scr = client.get("/api/crm/vendor-feed?window=scraped", headers=dylog_h)
    assert r_scr.status_code == 200
    scr_data = r_scr.get_json()
    raw_scr_json = json.dumps(scr_data)
    assert scr_data["counts"]["scraped_total"] == 2
    assert scr_data["counts"]["selected_total"] == 1
    assert "7700001" not in raw_scr_json
    assert "7700002" not in raw_scr_json
    assert "7700003" not in raw_scr_json
    assert "emd_amount" not in raw_scr_json

    by_ref = {t["ref_code"]: t for t in scr_data["tenders"]}
    ref_short = make_ref_code(bid_short)
    ref_other = make_ref_code(bid_other)
    assert set(by_ref.keys()) == {ref_short, ref_other}

    # Verify Ministry/Organisation, Location, and EMD-derived Estimated Value ARE exposed!
    t1 = by_ref[ref_short]
    assert "Ministry of Defence" in t1["department"]
    assert "Indian Army" in t1["organisation"]
    assert t1["location"] == "Jammu & Kashmir"
    assert t1["est_value_inr"] == 4000000.0
    assert t1["est_value_estimated"] is True

    # 2. Window = "selected" initially has ONLY bid_short
    r_sel = client.get("/api/crm/vendor-feed?window=selected", headers=dylog_h)
    assert r_sel.status_code == 200
    sel_data = r_sel.get_json()
    assert [t["ref_code"] for t in sel_data["tenders"]] == [ref_short]

    # 3. Office Dell sync pushes BID_WITH_CONDITIONS for bid_other -> promotes it to Selected window!
    r_sync = client.post(
        "/api/crm/ai-shortlist-sync",
        headers=admin_h,
        json={
            "source": "office_dell_tender_ai_review",
            "items": [
                {
                    "bid_no": bid_other,
                    "review": {
                        "bid_no": bid_other,
                        "decision": "BID_WITH_CONDITIONS",
                        "one_line": "Matches Dylog 10L agricultural drone platform; confirm DGCA type cert.",
                        "what_is_asked": "Supply of 2 DGCA type-certified agricultural spraying quadcopters under GEM/2026/B/7700002.",
                        "delivery_and_location": "30 days delivery to ICAR Haryana.",
                    },
                },
                {
                    "bid_no": bid_power,
                    "review": {"bid_no": bid_power, "decision": "DO_NOT_BID", "one_line": "Skip UPS."},
                },
            ],
        },
    )
    assert r_sync.status_code == 200
    sync_res = r_sync.get_json()
    assert sync_res["processed_count"] == 2
    assert sync_res["drone_shortlisted_count"] == 1

    # Now Dylog's Selected window has BOTH drone tenders, and what_is_asked has GEM ID scrubbed!
    r_sel2 = client.get("/api/crm/vendor-feed?window=selected", headers=dylog_h)
    sel2 = r_sel2.get_json()
    assert sel2["counts"]["selected_total"] == 2
    other_item = next(t for t in sel2["tenders"] if t["ref_code"] == ref_other)
    assert "agricultural spraying quadcopters" in other_item["summary_brief"].lower()
    assert "7700002" not in other_item["summary_brief"]


def test_vendor_security_boundaries_no_rfp_access_and_admin_visibility_toggle(isolated_vendor_env):
    client = isolated_vendor_env["client"]
    dylog_h = isolated_vendor_env["dylog_headers"]
    admin_h = isolated_vendor_env["admin_headers"]
    svc: CRMService = isolated_vendor_env["svc"]
    tenders_dir = isolated_vendor_env["tenders_dir"]
    bid_short = isolated_vendor_env["bid_short"]
    ref_short = make_ref_code(bid_short)

    # Move tender into Dylog's CRM folder and attach a CSV BOQ + PDF Tech Spec
    moved = svc.move_tenders_to_folder([bid_short], company_id="rajiv_mital", fetch_gem_annexures=False, sync_master_and_sheets=False)
    crm_tender = moved["tenders"][0]
    rfp_file = next(f for f in crm_tender["files"] if f["file_kind"] == "rfp")

    # Add a pack file directly via build_or_refresh_vendor_pack
    pack_annex_dir = isolated_vendor_env["downloads_dir"] / "annexures"
    pack_annex_dir.mkdir(parents=True, exist_ok=True)
    (pack_annex_dir / "Flight_BOQ.csv").write_text("Item,Qty\nHexacopter,6\n", encoding="utf-8")
    scraped, _ = svc._get_scraped_record(bid_short)
    pack = build_or_refresh_vendor_pack(
        svc.repo,
        bid_short,
        scraped,
        str(isolated_vendor_env["downloads_dir"] / "GEM_2026_B_7700001.pdf"),
        tenders_root=str(tenders_dir),
        use_agy=False,
        allow_network_download=False,
    )
    assert len(pack["pack_files"]) == 1
    pf_id = pack["pack_files"][0]["id"]

    # 1. Dylog CAN inspect via ref_code; Main RFP & bid_no & emd_amount are strictly omitted!
    r_prev = client.get(f"/api/crm/tender-preview/{ref_short}", headers=dylog_h)
    assert r_prev.status_code == 200
    prev = r_prev.get_json()
    assert prev["bid_no"] == ""
    assert prev["emd_amount"] is None
    assert prev["local_pdf_url"] == ""
    assert prev["admin_vendor_pack"] is None
    assert prev["est_value_inr"] == 4000000.0
    assert all(f["file_kind"] != "rfp" for f in prev["files"])
    assert "7700001" not in json.dumps(prev)

    # 2. Admin inspecting same tender DOES see bid_no, Main RFP, and admin_vendor_pack!
    r_admin_prev = client.get(f"/api/crm/tender-preview/{bid_short}", headers=admin_h)
    assert r_admin_prev.status_code == 200
    adm_prev = r_admin_prev.get_json()
    assert adm_prev["bid_no"] == bid_short
    assert adm_prev["admin_vendor_pack"] is not None
    assert adm_prev["local_pdf_url"] != ""

    # 3. Dylog CANNOT fetch Main RFP via /api/crm/files/<rfp_id> OR direct /tenders/... route!
    r_rfp = client.get(f"/api/crm/files/{rfp_file['id']}", headers=dylog_h)
    assert r_rfp.status_code == 403
    r_direct = client.get("/tenders/downloads/GEM_2026_B_7700001.pdf", headers=dylog_h)
    assert r_direct.status_code == 403

    # 4. Dylog CAN preview & download visible pack CSV file, UNTIL Admin toggles vendor_visible=False!
    r_csv = client.get(f"/api/crm/pack-files/{pf_id}/csv-preview", headers=dylog_h)
    assert r_csv.status_code == 200
    assert r_csv.get_json()["rows"] == [["Hexacopter", "6"]]

    r_hide = client.post(f"/api/crm/pack-files/{pf_id}/visibility", headers=admin_h, json={"vendor_visible": False})
    assert r_hide.status_code == 200

    r_csv_blocked = client.get(f"/api/crm/pack-files/{pf_id}/csv-preview", headers=dylog_h)
    assert r_csv_blocked.status_code == 403

    # 5. Dylog CANNOT view non-drone tender belonging to another category!
    ref_power = make_ref_code(isolated_vendor_env["bid_power"])
    r_forbidden_cat = client.get(f"/api/crm/tender-preview/{ref_power}", headers=dylog_h)
    assert r_forbidden_cat.status_code == 403

    # 6. Dylog CAN submit Participation Decision using ref_code on a scraped drone tender!
    ref_other = make_ref_code(isolated_vendor_env["bid_other_drone"])
    r_dec = client.post(
        "/api/crm/vendor-feed/decision",
        headers=dylog_h,
        json={
            "ref_code": ref_other,
            "vendor_decision": "YES",
            "vendor_remarks": "We have DGCA type-certified 10L hexacopter ready in stock.",
        },
    )
    assert r_dec.status_code == 200
    dec_body = r_dec.get_json()
    assert dec_body["vendor_decision"] == "YES"
    assert dec_body["bid_no"] == ""


def test_realistic_deadline_filter_hides_expired_and_closing_soon_tenders(isolated_vendor_env):
    """Default screen feeds must hide expired and <5-day tenders while preserving
    explicit 'open', 'closing_soon', and 'all' filter modes across Vendor Feed & Folders.
    """
    client = isolated_vendor_env["client"]
    dylog_h = isolated_vendor_env["dylog_headers"]
    svc: CRMService = isolated_vendor_env["svc"]
    tenders_dir = str(isolated_vendor_env["tenders_dir"])

    now = datetime.datetime.now()
    bid_expired = "GEM/2026/B/7000901"
    bid_urgent = "GEM/2026/B/7000902"
    end_expired = (now - datetime.timedelta(days=45)).strftime("%d-%m-%Y %I:%M %p")
    end_urgent = (now + datetime.timedelta(days=2)).strftime("%d-%m-%Y %I:%M %p")

    existing_map = storage.load_existing_metadata(tenders_dir=tenders_dir)
    records = list(existing_map.values()) + [
        {
            "bid_no": bid_expired,
            "title": "Old August Quadcopter Tender",
            "department": "Ministry of Home Affairs",
            "start_date": (now - datetime.timedelta(days=60)).strftime("%d-%m-%Y"),
            "end_date": end_expired,
            "status": "Shortlisted",
            "analysis": {
                "is_expired": False,  # Stale flag from old scrape!
                "recommendation": "Pursue",
                "business_line": {"id": "drone", "label": "Drone / UAV"},
            },
        },
        {
            "bid_no": bid_urgent,
            "title": "Urgent 48-Hour FPV Drone Tender",
            "department": "Ministry of Defence",
            "start_date": (now - datetime.timedelta(days=10)).strftime("%d-%m-%Y"),
            "end_date": end_urgent,
            "status": "Shortlisted",
            "analysis": {
                "recommendation": "Pursue",
                "business_line": {"id": "drone", "label": "Drone / UAV"},
            },
        },
    ]
    storage.save_metadata(records, tenders_dir)

    # Also assign the expired tender into Dylog's CRM folder (simulating migrated August folder)
    svc.move_tenders_to_folder(
        [bid_expired, isolated_vendor_env["bid_short"]],
        company_id="rajiv_mital",
        fetch_gem_annexures=False,
        sync_master_and_sheets=False,
    )

    ref_expired = make_ref_code(bid_expired)
    ref_urgent = make_ref_code(bid_urgent)
    ref_short = make_ref_code(isolated_vendor_env["bid_short"])

    # 1. Default vendor feed (deadline_scope omitted -> 'realistic') hides BOTH expired & urgent!
    r_real = client.get("/api/crm/vendor-feed?window=selected", headers=dylog_h)
    assert r_real.status_code == 200
    real_json = r_real.get_json()
    assert real_json["deadline_scope"] == "realistic"
    real_refs = {t["ref_code"] for t in real_json["tenders"]}
    assert ref_short in real_refs
    assert ref_expired not in real_refs
    assert ref_urgent not in real_refs
    assert real_json["counts"]["archived_hidden"] >= 2
    assert all((t["days_left"] or 0) >= 5 for t in real_json["tenders"])

    # 2. 'open' includes the 2-day urgent tender, still hides the expired August tender!
    r_open = client.get("/api/crm/vendor-feed?window=selected&deadline_scope=open", headers=dylog_h)
    open_refs = {t["ref_code"] for t in r_open.get_json()["tenders"]}
    assert ref_urgent in open_refs
    assert ref_short in open_refs
    assert ref_expired not in open_refs

    # 3. 'closing_soon' isolates ONLY the <5-day open tender!
    r_soon = client.get("/api/crm/vendor-feed?window=selected&deadline_scope=closing_soon", headers=dylog_h)
    soon_refs = {t["ref_code"] for t in r_soon.get_json()["tenders"]}
    assert soon_refs == {ref_urgent}

    # 4. 'all' surfaces the archived/expired tender when explicitly requested!
    r_all = client.get("/api/crm/vendor-feed?window=selected&deadline_scope=all", headers=dylog_h)
    all_refs = {t["ref_code"] for t in r_all.get_json()["tenders"]}
    assert {ref_short, ref_urgent, ref_expired}.issubset(all_refs)

    # 5. CRM Folders endpoint (/api/crm/tenders?deadline_scope=realistic) hides expired dossiers too!
    r_folders_real = client.get("/api/crm/tenders?deadline_scope=realistic", headers=dylog_h)
    assert r_folders_real.status_code == 200
    folder_real_refs = {t["ref_code"] for t in r_folders_real.get_json()["tenders"]}
    assert folder_real_refs == {ref_short}

    r_folders_all = client.get("/api/crm/tenders?deadline_scope=all", headers=dylog_h)
    folder_all_refs = {t["ref_code"] for t in r_folders_all.get_json()["tenders"]}
    assert folder_all_refs == {ref_short, ref_expired}

    # 6. Invalid deadline_scope returns 400 Bad Request
    r_bad = client.get("/api/crm/vendor-feed?deadline_scope=invalid_mode", headers=dylog_h)
    assert r_bad.status_code == 400
