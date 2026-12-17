"""The Order Hub demo: its incidents are sound, and the agent pipeline repairs each one.

The live model is never called here. A scripted model replays the reference repair, so these
tests prove the evaluation and the controller (snapshot, plan, edit, test, independent checks,
apply), not the model's skill. ``python -m demo.orderhub master`` is the live counterpart.
"""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import demo.orderhub.__main__ as hub
from demo.orderhub.incidents import INCIDENTS, SHOP_TEMPLATE, apply_edits
from demo.orderhub.provider import create_app
from driftpilot.agent.loop import Action
from driftpilot.agent.sandbox import Result, Snapshot
from driftpilot.agent.service import run
from driftpilot.agent.workspace import Workspace
from driftpilot.config import load_config
from driftpilot.contract import Contract, ContractStore
from driftpilot.shape import infer_shape

APIS = list(INCIDENTS)
LAUNCH = (
    "import sys,unittest; sys.path.insert(0,'.'); "
    "s=unittest.defaultTestLoader.discover('tests',sys.argv[1]); "
    "r=unittest.TextTestRunner(verbosity=2).run(s); "
    "sys.exit(0 if r.wasSuccessful() and r.testsRun else 1)"
)


class HostBox:
    """The sandbox's contract (status, output, count), run on this machine. Tests only."""

    def test(self, files, pattern="test*.py"):
        with tempfile.TemporaryDirectory() as tmp:
            for name, source in files.items():
                path = Path(tmp, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(source.encode())
            proc = subprocess.run(
                [sys.executable, "-I", "-c", LAUNCH, pattern],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=120,
            )
        out = proc.stderr
        ran = re.search(r"^Ran (\d+) tests? in ", out, re.M)
        n = int(ran[1]) if ran else 0
        status = "blocked"
        if n and proc.returncode == 0:
            status = "passed"
        elif n and "FAILED (" in out and "_FailedTest" not in out:
            status = "failed"
        return Result(status, out[-3000:], n)


def template_files(version_of=None):
    files = {
        p.relative_to(SHOP_TEMPLATE).as_posix(): p.read_text(encoding="utf-8")
        for p in SHOP_TEMPLATE.rglob("*.py")
        if "__pycache__" not in p.parts
    }
    for api, incident in INCIDENTS.items():
        version = (version_of or {}).get(api, "v1")
        files[f"tests/test_{api}.py"] = incident.replay_test(version)
    return files


CHECK = "tests/test_driftpilot_independent.py"


def test_provider_serves_both_versions():
    client = TestClient(create_app())
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/tax/rates").json() == INCIDENTS["tax"].v1
    assert client.post("/__admin/version", json={"api": "tax", "version": "v2"}).status_code == 200
    assert client.get("/tax/rates").json() == INCIDENTS["tax"].v2
    assert client.get("/shipping/parcels").json() == INCIDENTS["shipping"].v1
    assert client.post("/__admin/version", json={"api": "tax", "version": "v9"}).status_code == 422
    client.post("/__admin/reset", json={})
    assert set(client.get("/__admin/versions").json().values()) == {"v1"}


def test_app_passes_against_every_v1_provider():
    result = HostBox().test(template_files())
    assert result.status == "passed", result.output
    assert result.count >= 2 * len(APIS)


@pytest.mark.parametrize("api", APIS)
def test_incident_gates(api):
    """3A-style gate: the change breaks the app; naive fixes fail; the reference passes."""
    incident = INCIDENTS[api]
    box = HostBox()
    broken = template_files({api: "v2"})
    assert box.test(broken).status == "failed"
    assert box.test({**broken, CHECK: incident.checks()}, Path(CHECK).name).status == "failed"
    fixed = apply_edits(broken, incident)
    assert box.test(fixed).status == "passed"
    assert box.test({**fixed, CHECK: incident.checks()}, Path(CHECK).name).status == "passed"
    naive = apply_edits(broken, incident, "naive")
    caught = box.test(naive).status == "failed" or (
        box.test({**naive, CHECK: incident.checks()}, Path(CHECK).name).status == "failed"
    )
    assert caught, f"the naive {api} fix was not caught"


def test_checks_never_reach_the_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "groq_key_from_repo", lambda: "")
    monkeypatch.setattr(hub, "wsl_distro", lambda: "Ubuntu-26.04")
    shop = hub.setup(tmp_path / "ws", quiet=True)
    names = {p.name for p in shop.rglob("*.py")}
    assert not any(n.startswith("test_driftpilot") for n in names)
    for incident in INCIDENTS.values():
        assert "Independent" not in "".join(
            p.read_text(encoding="utf-8") for p in (shop / "tests").glob("*.py")
        )
        assert incident.checks()
    settings = json.loads((shop / ".vscode/settings.json").read_text(encoding="utf-8"))
    assert settings["terminal.integrated.env.windows"]["DRIFTPILOT_WSL_DISTRO"] == "Ubuntu-26.04"
    assert not (shop / ".env").exists()
    assert subprocess.run(
        ["git", "status", "--porcelain"], cwd=shop, capture_output=True, text=True
    ).stdout == ""
    snap = Snapshot.read(shop)
    assert "hub/main.py" in snap.files and all(not p.startswith(".") for p in snap.files)


def _contracts(cfg, drifted):
    store = ContractStore(cfg.state_dir)
    for api, incident in INCIDENTS.items():
        endpoint = cfg.apis[api].endpoints[0]
        for kind in ("baseline", "observed"):
            data = incident.v2 if (api == drifted and kind == "observed") else incident.v1
            store.save(
                kind,
                Contract(
                    api=api,
                    endpoint_id=endpoint.id,
                    path=endpoint.path,
                    method="GET",
                    status=200,
                    shape=infer_shape(data),
                    auth={"placement": "none"},
                    pagination={"style": "none"},
                    sample_count=1,
                    observed_at="2026-12-17T00:00:00Z",
                ),
            )


def _scripted(incident, shop):
    paths = sorted({path for path, _, _ in incident.reference})
    steps = [
        Action(tool="search", path="", target=incident.api, value="Find the client."),
        Action(
            tool="plan", path=",".join(paths), target="", value="Migrate the readers; test."
        ),
    ]
    for path, old, new in incident.reference:
        steps.append(Action(tool="edit", path=path, target=old, value=new))
    steps += [
        Action(tool="test", path="", target="", value="Confirm the reproduction passes."),
        Action(tool="finish", path="", target="", value=f"Migrated {incident.api}"),
    ]
    return iter(steps)


@pytest.mark.parametrize("api", APIS)
def test_agent_pipeline_repairs_and_applies(tmp_path, monkeypatch, api):
    monkeypatch.setattr(hub, "groq_key_from_repo", lambda: "")
    monkeypatch.setattr(hub, "wsl_distro", lambda: None)
    incident = INCIDENTS[api]
    shop = hub.setup(tmp_path / "ws", quiet=True)
    hub.write(shop / "tests" / f"test_{api}.py", incident.replay_test("v2"))
    cfg = load_config(shop / "driftpilot.yaml")
    _contracts(cfg, api)
    before = {p: (shop / p).read_bytes() for p in Snapshot.read(shop).files}
    steps = _scripted(incident, shop)
    notes = []
    report = run(
        cfg,
        model=lambda messages: next(steps),
        box=HostBox(),
        oracle=incident.checks(),
        apply=True,
        notes=lambda kind, text: notes.append((kind, text)),
    )
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["status"] == "verified", data
    assert any(f"hub/clients/{api}.py" in line for line in data["coverage"]), data["coverage"]
    expected = apply_edits({p: b.decode() for p, b in before.items()}, incident)
    for path in sorted({p for p, _, _ in incident.reference}):
        assert (shop / path).read_bytes() == expected[path].encode()
    untouched = set(before) - {p for p, _, _ in incident.reference}
    assert all((shop / p).read_bytes() == before[p] for p in untouched)
    assert ("applied" in {k for k, _ in notes}) and notes[-1][1].startswith("verified")
    assert HostBox().test(Snapshot.read(shop).files).status == "passed"


def test_agent_rejects_a_naive_repair(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "groq_key_from_repo", lambda: "")
    monkeypatch.setattr(hub, "wsl_distro", lambda: None)
    incident = INCIDENTS["shipping"]
    shop = hub.setup(tmp_path / "ws", quiet=True)
    hub.write(shop / "tests/test_shipping.py", incident.replay_test("v2"))
    cfg = load_config(shop / "driftpilot.yaml")
    _contracts(cfg, "shipping")
    original = (shop / "hub/clients/shipping.py").read_bytes()
    path, old, new = incident.naive[0]
    steps = iter(
        [
            Action(tool="plan", path=path, target="", value="convert grams"),
            Action(tool="edit", path=path, target=old, value=new),
            Action(tool="finish", path="", target="", value="done"),
        ]
    )
    report = run(
        cfg, model=lambda m: next(steps), box=HostBox(), oracle=incident.checks(), apply=True
    )
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["status"] == "needs_review" and "applied" not in data
    assert (shop / "hub/clients/shipping.py").read_bytes() == original


def test_workspace_offers_every_endpoint_to_the_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "groq_key_from_repo", lambda: "")
    monkeypatch.setattr(hub, "wsl_distro", lambda: None)
    shop = hub.setup(tmp_path / "ws", quiet=True)
    cfg = load_config(shop / "driftpilot.yaml")
    work = Workspace(Snapshot.read(shop), cfg, HostBox())
    for api, incident in INCIDENTS.items():
        found = work.index.targets(cfg.apis[api].base_url, "GET", incident.route)
        assert found == [f"hub/clients/{api}.py"], api
