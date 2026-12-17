import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from driftpilot.config import load_config


def test_new_repository(tmp_path, run_cli, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.py").write_text("""
import requests as web
import httpx
raise AssertionError("must never execute")
r = web.get("https://api.example.org/products?key=SECRET")
web.get("https://api.example.org/products")
web.get("https://me:SECRET@private.example.org/account")
web.get(url)
web.post("https://api.example.org/buy")
client = httpx.Client(base_url="http://inventory:8080")
client.get("/stock")
""")
    (tmp_path / "broken.py").write_text("def (")
    (tmp_path / "env").mkdir()
    (tmp_path / "env/pyvenv.cfg").touch()
    (tmp_path / "env/vendor.py").write_text('import requests; requests.get("https://SECRET")')
    result = run_cli("discover", "--json")
    assert result.exit_code == 0, result.output
    assert "SECRET" not in result.output
    data = json.loads(result.output)
    assert len(data["calls"]) == 4
    assert len(data["warnings"]) == 3
    assert not (tmp_path / "driftpilot.yaml").exists()
    assert run_cli("init").exit_code == 0
    path = tmp_path / "driftpilot.yaml"
    before = path.read_bytes()
    assert b"SECRET" not in before
    cfg = load_config(path)
    endpoints = [ep for api in cfg.apis.values() for ep in api.endpoints]
    assert len(endpoints) == 3 and all(not ep.probe for ep in endpoints)
    assert run_cli("init").exit_code == 2 and path.read_bytes() == before
    assert run_cli("doctor").exit_code == 1
    assert not (tmp_path / ".driftpilot").exists()


def test_ready_and_baseline(tmp_path, run_cli):
    (tmp_path / "shop.py").write_text('from httpx import get; get("https://shop.example/items")')
    assert run_cli("init", str(tmp_path)).exit_code == 0
    path = tmp_path / "driftpilot.yaml"
    raw = yaml.safe_load(path.read_text())
    (api,) = raw["apis"].values()
    api["endpoints"][0]["probe"] = True
    path.write_text(yaml.safe_dump(raw))
    result = run_cli("doctor", "-c", str(path))
    assert result.exit_code == 0, result.output
    assert "snapshot" in result.output
    assert "verify.test_command" in result.output


def test_no_calls_and_invalid_root(tmp_path, run_cli):
    assert run_cli("init", str(tmp_path)).exit_code == 1
    assert not (tmp_path / "driftpilot.yaml").exists()
    assert run_cli("discover", str(tmp_path / "absent")).exit_code == 2


def test_ambiguous_calls(tmp_path, run_cli):
    (tmp_path / "svc.py").write_text(
        'import httpx; httpx.get("https://a/items"); httpx.get("https://b/items")'
    )
    assert run_cli("init", str(tmp_path)).exit_code == 0
    result = run_cli("doctor", "-c", str(tmp_path / "driftpilot.yaml"))
    assert result.exit_code == 1
    assert "ambiguous" in result.output


def test_imported_method_scans_reads_and_respects_shadowing(tmp_path, run_cli):
    from driftpilot.usage import scan

    (tmp_path / "catalog.py").write_text("""
from httpx import get as fetch
def price():
    return fetch("https://shop.example/items").json()["price"]

def local(fetch):
    return fetch("https://shop.example/items")
""")
    assert run_cli("init", str(tmp_path)).exit_code == 0
    index = scan(load_config(tmp_path / "driftpilot.yaml"))
    assert len(index.call_sites) == 1
    assert index.reads[0].path == "$.price"


def test_static_base_and_variable_paths(tmp_path, run_cli):
    (tmp_path / "catalog.py").write_text("""
import httpx as h
BASE = "https://catalog.example/v1"
h.get(f"{BASE}/items?key=SECRET")
h.get(BASE + "/orders")
h.get(f"{BASE}/items/{user_id}")
h.get("https://catalog.example/token/SECRET")
""")
    result = run_cli("discover", str(tmp_path), "--json")
    data = json.loads(result.output)
    assert [c["path"] for c in data["calls"]] == ["/v1/items", "/v1/orders"]
    assert len(data["warnings"]) == 2
    assert "SECRET" not in result.output


def test_doctor_reports_missing_sources_and_invalid_origin(tmp_path, run_cli):
    path = tmp_path / "driftpilot.yaml"
    path.write_text("""
version: 1
apis:
  catalog:
    base_url: wrong
    endpoints: [{id: products, path: /products}]
code: {paths: [missing]}
""")
    result = run_cli("doctor", "-c", str(path))
    assert result.exit_code == 1
    assert "base_url" in result.output and "Missing source" in result.output


@pytest.mark.e2e
def test_installed_cli_with_new_consumer(tmp_path, monkeypatch):
    """No demo-specific code or config. Exercise the installed package outside the checkout."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    class Catalog(BaseHTTPRequestHandler):
        field = "price"
        requests = 0

        def do_GET(self):
            Catalog.requests += 1
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({self.field: 35}).encode())

    def run(*args, expected=0):
        result = subprocess.run(
            [sys.executable, "-I", "-m", "driftpilot", *args],
            cwd=tmp_path,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
        assert result.returncode == expected, result.stdout + result.stderr
        return result.stdout

    with ThreadingHTTPServer(("127.0.0.1", 0), Catalog) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/catalog"
            source = tmp_path / "catalog.py"
            original = (
                f'import httpx\ndef total():\n    return httpx.get("{url}").json()["price"] * 2\n'
            )
            source.write_text(original)
            assert len(json.loads(run("discover", "--json"))["calls"]) == 1
            run("init")
            run("doctor", expected=1)
            config = tmp_path / "driftpilot.yaml"
            config.write_text(config.read_text().replace("probe: false", "probe: true"))
            run("doctor")
            run("scan")
            assert Catalog.requests == 0
            run("snapshot")
            run("check")
            Catalog.field = "unit_price"
            run("check", expected=1)
            path = tmp_path / ".driftpilot/reports/drift-report.json"
            assert json.loads(path.read_text(encoding="utf-8"))["summary"]["breaking"] == 1
            assert source.read_text() == original
        finally:
            server.shutdown()
            thread.join()
