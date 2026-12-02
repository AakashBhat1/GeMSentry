"""Global pytest fixtures keeping runtime state and live server config isolated per test."""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import paths  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_runtime_state_and_server_config(tmp_path, monkeypatch):
    """Ensure tests never read live config/server_config.json or overwrite last_scrape_status.json."""
    monkeypatch.setattr(
        paths,
        "LAST_SCRAPE_STATUS_PATH",
        str(tmp_path / "last_scrape_status.json"),
    )
    monkeypatch.setattr(
        paths,
        "SERVER_CONFIG_PATH",
        str(tmp_path / "server_config.json"),
    )
    monkeypatch.delenv("GEMSENTRY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("GEMSENTRY_HOST", raising=False)
