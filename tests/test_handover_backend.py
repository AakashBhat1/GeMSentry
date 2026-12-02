"""Regression coverage for the current backend handoff batch."""

import datetime
import threading
import time
import urllib.error
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

import app
import paths
from gemsentry import cli
from gemsentry.analysis import analyze_rfp_pdf
from gemsentry.defaults import DEFAULT_COMPANY_PROFILE, DEFAULT_SCORING_CONFIG
from gemsentry.scoring.dates import evaluate_date_window
from gemsentry.scoring.verdict import compute_recommendation
from gemsentry.sources.gem import client as gem_client
from gemsentry.textutils import _match_indian_state
from gemsentry.web import context, tenders


@pytest.mark.parametrize("phrase, expected", [
    ("project goals and milestones", None),
    ("supply of goat feed", None),
    ("Goan port", None),
    ("cargo aircraft", None),
    ("Goa Shipyard", "Goa"),
    ("Uttar Pradesh and Andhra Pradesh", "Uttar Pradesh"),
    ("Consignee: New Delhi", "Delhi"),
    ("Tamil\nNadu", "Tamil Nadu"),
])
def test_indian_state_matches_only_complete_names_in_text_order(phrase, expected):
    assert _match_indian_state(phrase) == expected


def test_pdf_page_counts_reason_and_config_override(tmp_path):
    pdf = tmp_path / "three_pages.pdf"
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)
    with pdf.open("wb") as handle:
        writer.write(handle)

    cfg = {**DEFAULT_SCORING_CONFIG, "analysis": {"max_pdf_pages": 2},
           "fit": {**DEFAULT_SCORING_CONFIG["fit"], "fit_min": 0},
           "status_thresholds": {"shortlist_min": 0, "reject_max": 0}}
    analysis = analyze_rfp_pdf(str(pdf), scoring_config=cfg,
                               company_profile=DEFAULT_COMPANY_PROFILE,
                               card_meta={"title": "Drone supply"})
    assert analysis["analysis_status"] == "ok"
    assert (analysis["pages_total"], analysis["pages_read"]) == (3, 2)
    assert analysis["pages_truncated"] is True
    assert "Analysed 2 of 3 pages; later terms not checked." in analysis["reasons"]
    assert analysis["terms_score"] == analysis["score"]
    assert "risk_score" not in analysis

    cfg["analysis"] = {"max_pdf_pages": 3}
    full = analyze_rfp_pdf(str(pdf), scoring_config=cfg,
                           company_profile=DEFAULT_COMPANY_PROFILE,
                           card_meta={"title": "Drone supply"})
    assert (full["pages_total"], full["pages_read"]) == (3, 3)
    assert full["pages_truncated"] is False
    assert not any("later terms not checked" in r for r in full["reasons"])
    assert full["recommendation"] == "Pursue"
    assert analysis["recommendation"] == "Review"


def test_truncated_pdf_cannot_be_pursue_but_drop_is_unchanged():
    cfg = DEFAULT_SCORING_CONFIG
    eligible = {"verdict": "eligible"}
    assert compute_recommendation(80, 95, eligible, False, cfg) == "Pursue"
    assert compute_recommendation(80, 95, eligible, False, cfg, truncated=True) == "Review"
    assert compute_recommendation(0, 95, eligible, False, cfg, truncated=True) == "Drop"


def test_old_start_has_no_default_penalty_but_opt_in_applies():
    now = datetime.datetime(2026, 3, 3)
    base = evaluate_date_window("29-01-2026", "30-03-2026",
                                DEFAULT_SCORING_CONFIG, now=now)
    enabled = {**DEFAULT_SCORING_CONFIG,
               "dates": {"stale_start_penalty": True, "stale_start_days": 30}}
    penalized = evaluate_date_window("29-01-2026", "30-03-2026",
                                     enabled, now=now)
    assert base["subscore"] == 1.0
    assert penalized["subscore"] == 0.5


def test_search_retries_with_backoff(monkeypatch):
    calls = []
    sleeps = []

    def post(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError("https://gem.gov.in", 503, "busy", {}, None)
        return {"response": {"response": {"docs": []}}}

    monkeypatch.setattr(gem_client, "_post_search_page", post)
    monkeypatch.setattr(gem_client.random, "uniform", lambda *_args: 0)
    monkeypatch.setattr(gem_client, "time", SimpleNamespace(monotonic=time.monotonic,
                                                           sleep=sleeps.append))
    assert gem_client.fetch_keyword_bids_api("radar", "", "", max_pages=1,
                                             retries=1, deadline=30) == []
    assert len(calls) == 2
    assert sleeps == [1]


def test_search_honors_retry_after(monkeypatch):
    sleeps = []
    calls = []

    def post(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError("https://gem.gov.in", 429, "slow",
                                         {"Retry-After": "5"}, None)
        return {"response": {"response": {"docs": []}}}

    monkeypatch.setattr(gem_client, "_post_search_page", post)
    monkeypatch.setattr(gem_client.random, "uniform", lambda *_args: 0)
    monkeypatch.setattr(gem_client, "time", SimpleNamespace(monotonic=time.monotonic,
                                                           sleep=sleeps.append))
    gem_client.fetch_keyword_bids_api("radar", "", "", max_pages=1,
                                      retries=1, deadline=30)
    assert sleeps == [5]


def test_403_stops_shared_search_workers(monkeypatch):
    stop = threading.Event()
    calls = []

    def blocked(*_args, **_kwargs):
        calls.append(1)
        raise urllib.error.HTTPError("https://gem.gov.in", 403, "forbidden", {}, None)

    monkeypatch.setattr(gem_client, "_post_search_page", blocked)
    with pytest.raises(gem_client.SessionBlocked, match="results incomplete"):
        gem_client.fetch_keyword_bids_api("radar", "", "", max_pages=1,
                                          stop_event=stop)
    assert stop.is_set()
    with pytest.raises(gem_client.SessionBlocked):
        gem_client.fetch_keyword_bids_api("camera", "", "", max_pages=1,
                                          stop_event=stop)
    assert len(calls) == 1


class _FakeRegistry:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result or [], error, []

    def __call__(self):
        return self

    def fetch_from_all_active(self, keywords, max_pages):
        self.calls.append((list(keywords), max_pages))
        if self.error:
            raise self.error
        return self.result


def test_cli_clean_and_filter_only_runs_return_zero(monkeypatch):
    registry = _FakeRegistry()
    monkeypatch.setattr(cli, "scrape", lambda **_kwargs: ([], 0))
    monkeypatch.setattr(cli, "SourceRegistry", registry)
    monkeypatch.setattr(cli, "load_existing_metadata", lambda: {})
    assert cli.main(["--keywords", "radar"]) == 0
    assert cli.main(["--filter-only"]) == 0
    assert len(registry.calls) == 1


def test_cli_always_runs_non_gem_portals_and_accepts_old_gem_flags(monkeypatch):
    registry = _FakeRegistry(result=[{"tender_id": "BHEL-1"}])
    ingested = []
    monkeypatch.setattr(cli, "scrape", lambda **_kwargs: ([], 0))
    monkeypatch.setattr(cli, "SourceRegistry", registry)
    monkeypatch.setattr(cli, "ingest_external_tenders", lambda items, fetch_pdfs: ingested.append(items))
    monkeypatch.setattr(cli, "load_existing_metadata", lambda: {})

    # Flags an existing scheduled task may still pass must not break the run.
    code = cli.main([
        "--keywords", "radar", "--pages", "3", "--sort", "Bid-End-Date-Latest",
        "--target-per-keyword", "5", "--include-external",
    ])

    assert code == 0
    assert registry.calls and registry.calls[0][1] == 3
    assert ingested == [[{"tender_id": "BHEL-1"}]]


def test_cli_returns_two_when_a_portal_fails(monkeypatch):
    logged = []
    monkeypatch.setattr(cli, "scrape", lambda **_kwargs: ([], 0))
    monkeypatch.setattr(cli, "SourceRegistry", _FakeRegistry(error=RuntimeError("CPPP down")))
    monkeypatch.setattr(cli, "load_existing_metadata", lambda: {})
    monkeypatch.setattr(cli.logger, "error", lambda _fmt, warning: logged.append(warning))

    assert cli.main(["--keywords", "radar"]) == 2
    assert logged == ["External portal search did not complete: CPPP down"]


def test_non_json_search_response_blocks_session(monkeypatch):
    class HtmlResponse:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return b"<html>captcha challenge</html>"

    monkeypatch.setattr(gem_client, "_urlopen", lambda *_args, **_kwargs: HtmlResponse())
    stop = threading.Event()
    with pytest.raises(gem_client.SessionBlocked):
        gem_client.fetch_keyword_bids_api("radar", "", "", max_pages=1,
                                          stop_event=stop)
    assert stop.is_set()


@pytest.fixture
def no_auth_client(monkeypatch):
    monkeypatch.setattr(paths, "load_server_config", lambda: {"auth_token": "", "host": "127.0.0.1"})
    class NoopThread:
        def __init__(self, **_kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr(tenders.threading, "Thread", NoopThread)
    context.scrape_status["status"] = context.JOB_IDLE
    app.app.config["TESTING"] = True
    with app.app.test_client() as client:
        yield client
    context.scrape_status["status"] = context.JOB_IDLE


def test_scrape_rejects_cross_site_origin(no_auth_client):
    resp = no_auth_client.post("/api/scrape", json={"keywords": ["radar"]},
                                headers={"Origin": "https://attacker.example"})
    assert resp.status_code == 403


def test_scrape_accepts_same_origin_and_no_origin(no_auth_client):
    payload = {"keywords": ["radar"]}
    assert no_auth_client.post("/api/scrape", json=payload,
                               headers={"Origin": "http://localhost"}).status_code == 200
    context.scrape_status["status"] = context.JOB_IDLE
    assert no_auth_client.post("/api/scrape", json=payload).status_code == 200


def test_scrape_rejects_text_plain_and_cross_site_fetch_metadata(no_auth_client):
    assert no_auth_client.post("/api/scrape", data="{}",
                               content_type="text/plain").status_code == 415
    assert no_auth_client.post("/api/scrape", json={"keywords": ["radar"]},
                               headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


# --- GeM is manual-import only ----------------------------------------------

def test_single_bid_fetch_from_gem_is_gone(no_auth_client):
    resp = no_auth_client.post("/api/scrape/id", json={"bid_id": "GEM/2026/B/1"})

    assert resp.status_code == 410
    assert "manual-import only" in resp.get_json()["error"]


def test_status_reports_gem_manual_import_mode(no_auth_client):
    data = no_auth_client.get("/api/status").get_json()

    assert data["gem_mode"] == "manual_import"
    assert "Import GeM PDFs" in data["gem_notice"]


def _upload(client, name, body):
    import io as _io

    return client.post(
        "/api/gem/import",
        data={"file": (_io.BytesIO(body), name)},
        content_type="multipart/form-data",
    )


def test_gem_import_starts_a_job_for_a_valid_pdf(no_auth_client):
    resp = _upload(no_auth_client, "GeM-Bidding-1.pdf", b"%PDF-1.4 bid")

    assert resp.status_code == 202
    assert resp.get_json()["pdf_count"] == 1
    assert context.scrape_status["status"] == context.JOB_RUNNING
    assert context.scrape_status["job"] == "gem_import"


@pytest.mark.parametrize("name, body, fragment", [
    ("bids.rar", b"Rar!", "Upload a .zip"),
    ("bid.pdf", b"<html>login</html>", "not a PDF"),
])
def test_gem_import_rejects_bad_uploads(no_auth_client, name, body, fragment):
    resp = _upload(no_auth_client, name, body)

    assert resp.status_code == 400
    assert fragment in resp.get_json()["error"]
    assert context.scrape_status["status"] == context.JOB_IDLE


def test_gem_import_without_file_is_rejected(no_auth_client):
    resp = no_auth_client.post("/api/gem/import", data={}, content_type="multipart/form-data")

    assert resp.status_code == 400


def test_gem_import_refuses_while_another_job_runs(no_auth_client):
    context.scrape_status["status"] = context.JOB_RUNNING

    resp = _upload(no_auth_client, "GeM-Bidding-1.pdf", b"%PDF-1.4 bid")

    assert resp.status_code == 409


def test_gem_import_rejects_cross_site_upload(no_auth_client):
    import io as _io

    resp = no_auth_client.post(
        "/api/gem/import",
        data={"file": (_io.BytesIO(b"%PDF-1.4"), "a.pdf")},
        content_type="multipart/form-data",
        headers={"Origin": "https://attacker.example"},
    )

    assert resp.status_code == 403


@pytest.mark.parametrize("chunked", [False, True])
def test_gem_import_caps_request_size(no_auth_client, monkeypatch, chunked):
    import io as _io

    from werkzeug.datastructures import FileStorage
    from werkzeug.test import encode_multipart

    monkeypatch.setattr(tenders, "MAX_GEM_IMPORT_BYTES", 10)
    pdf = b"%PDF-1.4" + b"0" * (2 * 1024 * 1024)
    if chunked:
        # No Content-Length header: only the parser-level cap can stop it.
        boundary, body = encode_multipart({"file": FileStorage(_io.BytesIO(pdf), filename="a.pdf")})
        resp = no_auth_client.post(
            "/api/gem/import",
            input_stream=_io.BytesIO(body),
            content_type=f"multipart/form-data; boundary={boundary}",
            environ_overrides={"wsgi.input_terminated": True},
        )
    else:
        resp = _upload(no_auth_client, "a.pdf", pdf)

    assert resp.status_code == 413
    assert context.scrape_status["status"] == context.JOB_IDLE
