"""Regression tests for 2026-11-30 and 2026-12-01 production scraping reliability bugs."""

import http.client
import json
import os
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app  # noqa: E402
import paths  # noqa: E402
from gemsentry import config_store  # noqa: E402
from gemsentry.defaults import DEFAULT_SCORING_CONFIG  # noqa: E402
from gemsentry.search import SearchPlan  # noqa: E402
from gemsentry.sources.gem import client as gem_client  # noqa: E402
from gemsentry.web import context  # noqa: E402


class _JsonResp:
    def __init__(self, docs=None, num_found=None):
        docs = docs if docs is not None else []
        inner = {"docs": docs}
        if num_found is not None:
            inner["numFound"] = num_found
        self._raw = json.dumps({"response": {"response": inner}}).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self._raw


# ---------------------------------------------------------------------------
# 1. Transient connection drops & SSL EOF retries + CSRF/session bootstrap
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: http.client.RemoteDisconnected("Remote end closed connection without response"),
        lambda: urllib.error.URLError(ConnectionResetError(10054, "An existing connection was forcibly closed")),
        lambda: ConnectionAbortedError(10053, "Software caused connection abort"),
        lambda: BrokenPipeError(32, "Broken pipe"),
        lambda: ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
    ],
)
def test_connection_drops_retry_at_least_three_attempts_with_exponential_backoff(monkeypatch, exc_factory):
    calls = []
    sleeps = []
    monkeypatch.setattr(
        gem_client,
        "build_search_plan",
        lambda _kw, **_k: SearchPlan("radar", ("radar",), positive_terms=("radar",)),
    )
    monkeypatch.setattr(gem_client.random, "uniform", lambda *_args: 0.0)
    monkeypatch.setattr(
        gem_client,
        "time",
        SimpleNamespace(monotonic=time.monotonic, sleep=sleeps.append),
    )

    def flaky_urlopen(_req, **_kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise exc_factory()
        return _JsonResp([{
            "id": "501",
            "b_bid_number": ["GEM/2026/B/501"],
            "bd_category_name": ["Radar transceiver unit"],
        }])

    monkeypatch.setattr(gem_client, "_urlopen", flaky_urlopen)
    telemetry = {}
    out = gem_client.fetch_keyword_bids_api(
        "radar", "csrf_gem_cookie=tok", "tok", max_pages=1, telemetry=telemetry
    )

    assert len(calls) == 3
    assert sleeps == [1.5, 3.5]
    assert [t["bid_no"] for t in out] == ["GEM/2026/B/501"]
    assert telemetry["queries_succeeded"] == 1
    assert telemetry["queries_failed"] == 0


def test_ssl_certificate_verification_error_is_never_retried(monkeypatch):
    calls = []
    monkeypatch.setattr(
        gem_client,
        "build_search_plan",
        lambda _kw, **_k: SearchPlan("radar", ("radar",), positive_terms=("radar",)),
    )

    def bad_cert(_req, **_kwargs):
        calls.append(1)
        err = ssl.SSLCertVerificationError(1, "certificate verify failed")
        raise urllib.error.URLError(err)

    monkeypatch.setattr(gem_client, "_urlopen", bad_cert)
    telemetry = {}
    out = gem_client.fetch_keyword_bids_api("radar", "", "", max_pages=1, telemetry=telemetry)
    assert out == []
    assert len(calls) == 1
    assert telemetry["queries_failed"] == 1


def test_per_run_query_cache_deduplicates_shared_subqueries_and_filters_per_concept(monkeypatch):
    plans = {
        "drone": SearchPlan(
            canonical_keyword="drone",
            queries=("drone", "uav"),
            concept_id="c_drone",
            positive_terms=("drone", "uav"),
        ),
        "anti drone": SearchPlan(
            canonical_keyword="anti drone",
            queries=("anti drone", "drone"),
            concept_id="c_anti_drone",
            positive_terms=("anti drone",),
        ),
        "counter drone": SearchPlan(
            canonical_keyword="counter drone",
            queries=("counter drone", "drone", "anti drone"),
            concept_id="c_counter_drone",
            positive_terms=("counter drone", "anti drone"),
        ),
    }
    monkeypatch.setattr(gem_client, "build_search_plan", lambda kw, **_k: plans[kw])

    http_queries = []
    lock = threading.Lock()

    def fake_urlopen(req, **_kw):
        form = urllib.parse.parse_qs(req.data.decode("utf-8"))
        q = json.loads(form["payload"][0])["param"]["searchBid"]
        with lock:
            http_queries.append(q.casefold())
        docs = [
            {
                "id": "101",
                "b_bid_number": ["GEM/2026/B/101"],
                "bd_category_name": ["Agricultural Survey Drone"],
            },
            {
                "id": "102",
                "b_bid_number": ["GEM/2026/B/102"],
                "bd_category_name": ["Anti Drone Jammer System"],
            },
        ]
        return _JsonResp(docs if q.casefold() in {"drone", "anti drone"} else [], num_found=2)

    monkeypatch.setattr(gem_client, "_urlopen", fake_urlopen)

    cache = gem_client.GemQueryCache()
    drone_hits = gem_client.fetch_keyword_bids_api("drone", "", "", max_pages=1, query_cache=cache)
    anti_hits = gem_client.fetch_keyword_bids_api("anti drone", "", "", max_pages=1, query_cache=cache)
    counter_hits = gem_client.fetch_keyword_bids_api("counter drone", "", "", max_pages=1, query_cache=cache)

    # Unique queries across all 3 concepts are only: drone, uav, anti drone, counter drone (4 total, not 7!)
    assert sorted(http_queries) == ["anti drone", "counter drone", "drone", "uav"]
    assert http_queries.count("drone") == 1
    assert http_queries.count("anti drone") == 1
    assert cache.cache_hits == 3

    # Local concept verification still separates general drones from anti/counter-drone!
    assert {t["bid_no"] for t in drone_hits} == {"GEM/2026/B/101", "GEM/2026/B/102"}
    assert [t["bid_no"] for t in anti_hits] == ["GEM/2026/B/102"]
    assert anti_hits[0]["keyword"] == "anti drone"
    assert [t["bid_no"] for t in counter_hits] == ["GEM/2026/B/102"]
    assert counter_hits[0]["keyword"] == "counter drone"


def test_shared_rate_limiter_cools_down_other_workers_on_429(monkeypatch):
    limiter = gem_client.GemRateLimiter()
    sleeps = []
    monkeypatch.setattr(gem_client.random, "uniform", lambda a, _b: a)
    monkeypatch.setattr(
        gem_client,
        "time",
        SimpleNamespace(monotonic=time.monotonic, sleep=sleeps.append),
    )

    epoch, cooldown = limiter.record_429(retry_after=None)
    assert cooldown >= 4.25
    # Same worker that triggered epoch skips double-sleep; peer worker waits!
    assert limiter.wait_if_needed(max_wait=30, skip_epoch=epoch) == 0.0
    waited = limiter.wait_if_needed(max_wait=30, skip_epoch=None)
    assert waited >= 4.0
    assert len(sleeps) == 1


# ---------------------------------------------------------------------------
# 4. Persist last_scrape_status.json across restarts & heal stale "running"
# ---------------------------------------------------------------------------

def test_last_scrape_status_persists_and_reloads_across_restart(tmp_path, monkeypatch):
    status_file = tmp_path / "last_scrape_status.json"
    monkeypatch.setattr(paths, "LAST_SCRAPE_STATUS_PATH", str(status_file))
    monkeypatch.setattr(context.logging_setup, "clear_log_buffer", lambda: None)
    monkeypatch.setattr(
        context.logging_setup,
        "get_session_path",
        lambda: os.path.join(paths.ROOT, "logs", "scrapes", "scrape-20261201-060000.log"),
    )

    with context.status_lock:
        context.begin_job("scrape")
        context.scrape_status["new_count"] = 19

    context.finish_job(
        context.OUTCOME_PARTIAL,
        warnings=["GeM API failed after retries on 2/40 queries (HTTP 429); results may be incomplete"],
    )
    assert status_file.is_file()

    # Simulate fresh process memory after desktop reboot
    with context.status_lock:
        context.scrape_status.update({
            "status": context.JOB_IDLE,
            "job": None,
            "outcome": None,
            "error": None,
            "warnings": [],
            "current_keyword": "",
            "new_count": 0,
            "start_time": None,
            "log_session_path": None,
        })
    monkeypatch.setattr(context.logging_setup, "get_session_path", lambda: None)
    context.load_persisted_scrape_status()

    monkeypatch.setattr(paths, "load_server_config", lambda: {"auth_token": "", "host": "127.0.0.1"})
    app.app.config["TESTING"] = True
    with app.app.test_client() as client:
        body = client.get("/api/status").get_json()

    assert body["status"] == "idle"
    assert body["outcome"] == "partial"
    assert body["new_count"] == 19
    assert body["log_session_path"] == "logs/scrapes/scrape-20261201-060000.log"
    assert body["warnings"] == [
        "GeM API failed after retries on 2/40 queries (HTTP 429); results may be incomplete"
    ]


def test_stale_running_status_heals_to_failed_on_startup(tmp_path, monkeypatch):
    status_file = tmp_path / "last_scrape_status.json"
    monkeypatch.setattr(paths, "LAST_SCRAPE_STATUS_PATH", str(status_file))
    status_file.write_text(
        json.dumps({
            "status": "running",
            "job": "scrape",
            "outcome": None,
            "error": None,
            "warnings": [],
            "current_keyword": "drone",
            "new_count": 4,
            "start_time": "2026-12-01T06:00:00",
            "log_session_path": "logs/scrapes/scrape-20261201-060000.log",
        }),
        encoding="utf-8",
    )

    restored = context.load_persisted_scrape_status()
    assert restored["status"] == context.JOB_IDLE
    assert restored["outcome"] == context.OUTCOME_FAILED
    assert restored["error"] == "Server restarted while job was running"
    assert restored["current_keyword"] == ""
    assert restored["log_session_path"] == "logs/scrapes/scrape-20261201-060000.log"

    persisted_after = json.loads(status_file.read_text(encoding="utf-8"))
    assert persisted_after["status"] == "idle"
    assert persisted_after["outcome"] == "failed"


# ---------------------------------------------------------------------------
# 5. Focused keywords & max_workers defaults
# ---------------------------------------------------------------------------

def test_focused_dell_keywords_and_worker_defaults_present():
    assert DEFAULT_SCORING_CONFIG["search"]["max_workers"] == 3
    assert config_store.load_scoring_config()["search"]["max_workers"] == 3

    raw_lines = config_store.read_keyword_lines()
    lowered = [ln.casefold() for ln in raw_lines]
    assert len(lowered) == len(set(lowered)), "keywords.csv contains case-insensitive duplicates"

    required_11 = [
        "indigenization",
        "REVERSE ENGINEERING",
        "PROTOTYPE DEVELOPMENT",
        "DC-DC CONVERTER",
        "AC-DC CONVERTER",
        "SSPA",
        "LRU",
        "PCB DESIGN",
        "PRINTED CIRCUIT BOARD",
        "FPGA",
        "SEMICONDUCTOR",
    ]
    lowered_set = set(lowered)
    for kw in required_11:
        assert kw.casefold() in lowered_set, f"Missing focused keyword in keywords.csv: {kw}"
