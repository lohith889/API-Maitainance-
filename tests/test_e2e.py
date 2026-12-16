"""End-to-end demo (CLAUDE.md section 5.4, Phase 10).

A real uvicorn server on 127.0.0.1, the real CLI as ``sys.executable -m driftpilot``
subprocesses, and the demo consumer's own pytest as the verify command. No internet, no
Anthropic call. Run alone with ``python -m pytest -q -m e2e``.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
import yaml
from conftest import DEMO_DIR, REPO_ROOT

pytestmark = pytest.mark.e2e

SECRET = "e2e-secret-key-123"
STEP_TIMEOUT_S = 120


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sources(directory: Path) -> dict[str, str]:
    """sha256 of every source file below ``directory`` (caches excluded), by posix path."""
    skip = {"__pycache__", ".pytest_cache"}
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file() and not skip & set(path.relative_to(directory).parts)
    }


@dataclass
class Step:
    name: str
    returncode: int
    output: str


@dataclass
class DemoRun:
    work: Path
    base_url: str
    steps: dict[str, Step] = field(default_factory=dict)
    reports: dict[str, dict] = field(default_factory=dict)
    consumer_after_v2_fix: dict[str, str] = field(default_factory=dict)
    consumer_after_v3_fix: dict[str, str] = field(default_factory=dict)
    markdown_v3: str = ""
    demo_sources_before: dict[str, str] = field(default_factory=dict)
    demo_sources_after: dict[str, str] = field(default_factory=dict)


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory):
    """A uvicorn PayFlow server on a free port; stopped in the finalizer."""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "PAYFLOW_API_KEY": SECRET, "PYTHONIOENCODING": "utf-8"}
    log = tmp_path_factory.mktemp("server") / "uvicorn.log"
    with log.open("wb") as log_file:
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "demo.provider.app:app",
                "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
            ],  # fmt: skip
            cwd=REPO_ROOT,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 15
            while True:
                if proc.poll() is not None:
                    pytest.fail(f"uvicorn exited early:\n{log.read_text(errors='replace')}")
                try:
                    if httpx.get(f"{base_url}/healthz", timeout=1).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if time.monotonic() > deadline:
                    pytest.fail("the demo server did not answer /healthz within 15 s")
                time.sleep(0.1)
            yield base_url
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@pytest.fixture(scope="module")
def demo_run(server: str, tmp_path_factory: pytest.TempPathFactory) -> DemoRun:
    """Run every stage of section 5.4 once and record what happened."""
    import shutil

    work = tmp_path_factory.mktemp("e2e")
    shutil.copytree(
        DEMO_DIR / "consumer",
        work / "consumer",
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"),
    )
    shutil.copy2(DEMO_DIR / "driftpilot.yaml", work / "driftpilot.yaml")

    env = {
        **os.environ,
        "PAYFLOW_BASE_URL": server,
        "PAYFLOW_API_KEY": SECRET,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    run = DemoRun(work=work, base_url=server, demo_sources_before=_sources(DEMO_DIR / "consumer"))
    config = work / "driftpilot.yaml"

    def execute(name: str, *args: str) -> Step:
        proc = subprocess.run(
            [sys.executable, *args],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=STEP_TIMEOUT_S,
        )
        step = Step(name, proc.returncode, proc.stdout + proc.stderr)
        run.steps[name] = step
        return step

    def cli(name: str, *args: str) -> Step:
        return execute(name, "-m", "driftpilot", "-c", str(config), *args)

    def consumer_tests(name: str) -> Step:
        return execute(name, "-m", "pytest", "-q", "consumer")

    def switch(version: str) -> None:
        response = httpx.post(f"{server}/__admin/version", json={"version": version}, timeout=5)
        assert response.status_code == 200

    def report(name: str) -> None:
        path = work / ".driftpilot" / "reports" / "drift-report.json"
        run.reports[name] = json.loads(path.read_text(encoding="utf-8"))

    switch("v1")
    cli("v1 snapshot", "snapshot")
    consumer_tests("v1 tests")

    switch("v2")
    consumer_tests("v2 tests before fix")
    cli("v2 check", "check")
    report("v2")
    cli("v2 fix", "fix")
    consumer_tests("v2 tests after fix")
    run.consumer_after_v2_fix = _sources(work / "consumer")
    cli("v2 check after fix", "check")
    cli("v2 accept", "accept")

    switch("v3")
    cli("v3 check", "check")
    report("v3")
    run.markdown_v3 = (work / ".driftpilot" / "reports" / "drift-report.md").read_text(
        encoding="utf-8"
    )
    cli("v3 fix", "fix")
    run.consumer_after_v3_fix = _sources(work / "consumer")

    switch("v1")
    run.demo_sources_after = _sources(DEMO_DIR / "consumer")
    return run


def _findings(run: DemoRun, stage: str) -> list[dict]:
    return run.reports[stage]["findings"]


def _pick(findings: list[dict], kind: str, path: str | None = None) -> dict:
    matches = [
        f
        for f in findings
        if f["change"]["kind"] == kind and (path is None or f["change"]["path"] == path)
    ]
    assert len(matches) == 1, f"expected one {kind} {path}, got {matches}"
    return matches[0]


def test_full_flow_v1_v2_v3(demo_run: DemoRun) -> None:
    steps = demo_run.steps

    def code(name: str) -> int:
        return steps[name].returncode

    def why(name: str) -> str:
        return f"{name}:\n{steps[name].output}"

    # v1: baseline recorded, the consumer works.
    assert code("v1 snapshot") == 0, why("v1 snapshot")
    assert code("v1 tests") == 0, why("v1 tests")
    baseline = demo_run.work / ".driftpilot" / "baseline" / "payflow" / "list_invoices.json"
    assert baseline.is_file()

    # v2: the consumer breaks, check finds exactly the expected drift, fix repairs it.
    assert code("v2 tests before fix") != 0, why("v2 tests before fix")
    assert code("v2 check") == 1, why("v2 check")
    v2 = _findings(demo_run, "v2")
    assert demo_run.reports["v2"]["summary"] == {"breaking": 2, "risky": 0, "safe": 2}
    rename = _pick(v2, "field_renamed", "$.data[].amount")
    assert (rename["severity"], rename["fix"]["strategy"], rename["fix"]["fixer"]) == (
        "BREAKING", "auto", "rename_key",
    )  # fmt: skip
    assert rename["change"]["new_path"] == "$.data[].amount_due"
    retype = _pick(v2, "type_changed", "$.data[].number")
    assert (retype["severity"], retype["fix"]["strategy"], retype["fix"]["fixer"]) == (
        "BREAKING", "auto", "type_coerce",
    )  # fmt: skip
    assert _pick(v2, "field_removed", "$.data[].memo")["severity"] == "SAFE"
    assert _pick(v2, "field_added", "$.data[].currency")["severity"] == "SAFE"

    assert code("v2 fix") == 0, why("v2 fix")
    billing = (demo_run.work / "consumer" / "billing.py").read_text(encoding="utf-8")
    assert 'inv["amount_due"]' in billing
    assert 'str(inv["number"])' in billing
    assert code("v2 tests after fix") == 0, why("v2 tests after fix")
    assert code("v2 check after fix") == 0, why("v2 check after fix")
    assert code("v2 accept") == 0, why("v2 accept")

    # v3: auth is auto-fixable, pagination is not, so fix rolls everything back.
    assert code("v3 check") == 1, why("v3 check")
    assert demo_run.reports["v3"]["summary"]["breaking"] == 2
    auth = _pick(_findings(demo_run, "v3"), "auth_changed")
    assert (auth["severity"], auth["fix"]["strategy"], auth["fix"]["fixer"]) == (
        "BREAKING", "auto", "auth_move",
    )  # fmt: skip
    paging = _pick(_findings(demo_run, "v3"), "pagination_changed")
    assert (paging["severity"], paging["fix"]["strategy"], paging["fix"]["fixer"]) == (
        "BREAKING", "assisted", "pagination",
    )  # fmt: skip

    assert code("v3 fix") == 1, why("v3 fix")
    assert "Rolled back" in steps["v3 fix"].output, why("v3 fix")
    assert demo_run.consumer_after_v3_fix == demo_run.consumer_after_v2_fix
    assert "next_cursor" in demo_run.markdown_v3
    assert "cursor" in paging["fix"]["suggestion"]
    assert "next_cursor" in paging["fix"]["suggestion"]


def test_demo_sources_untouched(demo_run: DemoRun) -> None:
    assert demo_run.demo_sources_before
    assert demo_run.demo_sources_after == demo_run.demo_sources_before


def test_no_artifact_contains_secret(demo_run: DemoRun) -> None:
    """S1: nothing under .driftpilot/ (nor any step output) holds the credential."""
    needle = SECRET.encode()
    state_dir = demo_run.work / ".driftpilot"
    files = [path for path in state_dir.rglob("*") if path.is_file()]
    assert len(files) >= 6  # baseline, history, observed, reports, usage, .gitignore
    leaks = [path for path in files if needle in path.read_bytes()]
    assert not leaks, f"secret found in {leaks}"
    for step in demo_run.steps.values():
        assert SECRET not in step.output, step.name


def test_run_demo_script() -> None:
    proc = subprocess.run(
        [sys.executable, str(DEMO_DIR / "run_demo.py"), "--non-interactive"],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "every stage behaved as expected" in proc.stdout
    assert not (DEMO_DIR / ".work").exists(), "run_demo.py must clean up without --keep"


def test_workflow_example_valid() -> None:
    path = REPO_ROOT / "examples" / "github-workflow.yml"
    text = path.read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    assert isinstance(document, dict)
    assert "jobs" in document
    # YAML 1.1 reads the key `on` as True.
    triggers = document.get("on", document.get(True))
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    assert "driftpilot check" in text
    assert "--fail-on breaking" in text
    assert "driftpilot fix" in text
    assert "gh pr create" in text
    assert "--body-file .driftpilot/reports/drift-report.md" in text
    assert "secrets." in text


def test_live_demo_page_end_to_end(tmp_path: Path) -> None:
    """demo/live_demo.py: the interactive page's own API drives v1 -> v2 fix -> v3 rollback."""
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    work = tmp_path / "live"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    env.pop("PAYFLOW_API_KEY", None)
    log = tmp_path / "live.log"
    with log.open("wb") as log_file:
        proc = subprocess.Popen(
            [
                sys.executable, str(DEMO_DIR / "live_demo.py"), "--no-browser",
                "--port", str(port), "--workdir", str(work),
            ],  # fmt: skip
            cwd=REPO_ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT,
        )  # fmt: skip
        try:
            client = httpx.Client(base_url=base, timeout=120)
            deadline = time.monotonic() + 30
            while True:
                assert proc.poll() is None, log.read_text(errors="replace")
                try:
                    if client.get("/api/state").json()["baseline"]:
                        break
                except (httpx.HTTPError, ValueError, KeyError):
                    pass
                assert time.monotonic() < deadline, log.read_text(errors="replace")
                time.sleep(0.2)

            assert "DriftPilot live demo" in client.get("/").text

            def run(action: str) -> dict:
                response = client.post(f"/api/run/{action}")
                assert response.status_code == 200, response.text
                return response.json()

            def switch(version: str) -> None:
                assert client.post("/api/version", json={"version": version}).status_code == 200

            assert run("app")["exit"] == 0
            switch("v2")
            assert run("app")["exit"] != 0
            assert run("check")["exit"] == 1
            fixed = run("fix")
            assert fixed["exit"] == 0
            assert fixed["state"]["changed"] == [31, 36]
            assert run("app")["exit"] == 0
            assert run("check")["exit"] == 0
            assert run("accept")["exit"] == 0
            switch("v3")
            assert run("check")["exit"] == 1
            rolled = run("fix")
            assert rolled["exit"] == 1
            assert "Rolled back" in rolled["output"]
            assert rolled["state"]["changed"] == [31, 36]  # still the v2 patch, nothing from v3
            assert client.post("/api/version", json={"version": "v9"}).status_code == 422
            assert client.post("/api/run/nope").status_code == 404
            restarted = run("reset")
            assert restarted["exit"] == 0
            assert restarted["state"]["version"] == "v1" and restarted["state"]["changed"] == []
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
