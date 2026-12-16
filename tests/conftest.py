"""Shared fixtures. They grow phase by phase (see CLAUDE.md section 7)."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import Result
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from demo.provider.app import create_app
from driftpilot.cli import app as cli_app
from driftpilot.config import load_config
from driftpilot.probe import probe_all

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = REPO_ROOT / "demo"
PROVIDER_BASE_URL = "http://payflow.test"

# The demo config from CLAUDE.md section 5.3, byte-identical to demo/driftpilot.yaml
# (test_provider.py checks that).
DEMO_CONFIG_YAML = """\
version: 1
apis:
  payflow:
    base_url: ${PAYFLOW_BASE_URL:-http://127.0.0.1:8765}
    auth:
      value: ${PAYFLOW_API_KEY:-demo-key}
      placement: query
      name: api_key
    endpoints:
      - id: list_invoices
        method: GET
        path: /invoices
        params: {page: 1, limit: 2}
probe:
  max_pages: 3
  delay_s: 0
code:
  paths: [consumer]
  exclude: ["consumer/test_*.py"]
verify:
  test_command: "{python} -m pytest -q consumer"
"""


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Remove the demo's env vars so ${VAR:-default} defaults apply deterministically."""
    for var in ("PAYFLOW_BASE_URL", "PAYFLOW_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


@pytest.fixture
def write_config(tmp_path: Path):
    """Write YAML text to <dir>/driftpilot.yaml (dir defaults to tmp_path) and return its path."""

    def _write(text: str, directory: Path | None = None, name: str = "driftpilot.yaml") -> Path:
        target_dir = directory if directory is not None else tmp_path
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / name
        path.write_text(text, encoding="utf-8")
        return path

    return _write


@pytest.fixture
def provider():
    """``provider(version)``: an in-process PayFlow ``TestClient`` at http://payflow.test."""
    clients: list[TestClient] = []

    def _provider(version: str = "v1") -> TestClient:
        client = TestClient(create_app(version), base_url=PROVIDER_BASE_URL)
        clients.append(client)
        return client

    yield _provider
    for client in clients:
        client.close()


@pytest.fixture
def use_provider(monkeypatch: pytest.MonkeyPatch):
    """``use_provider(version)``: route ``driftpilot.probe.make_client`` to an in-process PayFlow.

    Every ``make_client`` call returns a fresh ``TestClient`` (the prober closes its clients) on
    one shared app, so a version switch through the returned client is seen by later probes.
    """
    clients: list[TestClient] = []

    def _use(version: str = "v1") -> TestClient:
        provider_app = create_app(version)

        def _make_client(api) -> TestClient:
            client = TestClient(provider_app, base_url=PROVIDER_BASE_URL)
            clients.append(client)
            return client

        monkeypatch.setattr("driftpilot.probe.make_client", _make_client)
        return _make_client(None)

    yield _use
    for client in clients:
        client.close()


@pytest.fixture
def contract_for(clean_env: pytest.MonkeyPatch):
    """``contract_for(version)``: probe that PayFlow version with the demo config.

    Returns the observed ``Contract`` (auth negotiation included: v3 moves auth to a header).
    """
    clients: list[TestClient] = []

    def _contract_for(version: str):
        cfg = load_config(DEMO_DIR / "driftpilot.yaml")
        client = TestClient(create_app(version), base_url=PROVIDER_BASE_URL)
        clients.append(client)
        results = probe_all(cfg, client_factory=lambda api: client, sleep=lambda _s: None)
        assert len(results) == 1
        return results[0].contract

    yield _contract_for
    for client in clients:
        client.close()


@pytest.fixture
def demo_workdir(tmp_path: Path) -> Path:
    """A disposable copy of demo/consumer and demo/driftpilot.yaml; returns its directory."""
    shutil.copytree(
        DEMO_DIR / "consumer",
        tmp_path / "consumer",
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"),
    )
    shutil.copy2(DEMO_DIR / "driftpilot.yaml", tmp_path / "driftpilot.yaml")
    return tmp_path


@pytest.fixture
def run_cli() -> Callable[..., Result]:
    """``run_cli(*args)``: invoke the CLI in-process; unexpected exceptions are re-raised."""
    runner = CliRunner()

    def _run(*args: str) -> Result:
        result = runner.invoke(cli_app, list(args))
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result

    return _run
