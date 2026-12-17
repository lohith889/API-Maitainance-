"""The agent-driven demo (demo/agentic): ParcelHub, ShipDesk, and ``fix --llm-only``.

The model is always a scripted fake or a ``httpx.MockTransport`` here (S9): the only real
Groq calls are the ones ``demo/agentic/run_agentic_demo.py`` makes when you run it yourself.
"""

from __future__ import annotations

import ast
import importlib.util
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import DEMO_DIR
from fastapi.testclient import TestClient

from demo.agentic.parcelhub.app import HEADER_AUTH_GONE, create_app
from driftpilot import usage as scanner
from driftpilot.classify import classify
from driftpilot.config import load_config
from driftpilot.contract import ContractStore
from driftpilot.diff import diff_contracts
from driftpilot.fixers import attach_suggestions, groq, run_fix, write_fix_record
from driftpilot.fixers.llm import FixProposal

AGENTIC = DEMO_DIR / "agentic"
BASE = "http://parcelhub.test"
KEY = "ph-demo-key"
EXPECTED_REPORT = {
    "weight_by_carrier": {"swift": 4.3, "nimbus": 4.5},
    "per_country": {"DE": 3, "FR": 2},
    "open": [
        "PH1002 -> Paris (in_transit)",
        "PH1003 -> Munich (in_transit)",
        "PH1004 -> Lyon (pending)",
    ],
}

# What a good model writes for the v2 API (grams, state, flat destination) ...
V2_FIXES = {
    "weight_by_carrier": '''\
def weight_by_carrier(shipments: list[dict]) -> dict[str, float]:
    """Total weight in kilograms per carrier."""
    totals: dict[str, float] = {}
    for shipment in shipments:
        carrier = shipment["carrier"]
        weight = shipment["weight"]
        kilos = weight["value"] / 1000 if weight["unit"] == "g" else weight["value"]
        totals[carrier] = totals.get(carrier, 0) + kilos
    return {carrier: round(total, 2) for carrier, total in totals.items()}
''',
    "shipments_per_country": """\
def shipments_per_country(shipments: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for shipment in shipments:
        country = shipment["destination_country"]
        counts[country] = counts.get(country, 0) + 1
    return counts
""",
    "open_labels": '''\
def open_labels(shipments: list[dict]) -> list[str]:
    """One label per shipment that is not delivered yet."""
    return [
        f'{shipment["tracking_number"]} -> {shipment["destination_city"]} ({shipment["state"]})'
        for shipment in shipments
        if shipment["state"] != "delivered"
    ]
''',
}
# ... and the mistake a careless one makes: it forgets that the weight is now in grams.
NAIVE_WEIGHT = V2_FIXES["weight_by_carrier"].replace(
    'kilos = weight["value"] / 1000 if weight["unit"] == "g" else weight["value"]',
    'kilos = weight["value"]',
)
V3_FIX = {
    "fetch_shipments": """\
def fetch_shipments(client: httpx.Client) -> list[dict]:
    shipments = []
    cursor = None
    while True:
        params = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        resp = client.get(
            "/shipments",
            params=params,
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
        resp.raise_for_status()
        body = resp.json()
        shipments.extend(body["data"])
        cursor = body["next_cursor"]
        if cursor is None:
            break
    return shipments
"""
}

_COUNTER = itertools.count()


# --------------------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def parcel_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("PARCELHUB_BASE_URL", "PARCELHUB_API_KEY", "GROQ_API_KEY", "GROQ_BASE_URL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def parcel_workdir(tmp_path: Path) -> Path:
    """A disposable copy of the ShipDesk app and its DriftPilot config."""
    shutil.copytree(
        AGENTIC / "shipdesk",
        tmp_path / "shipdesk",
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"),
    )
    shutil.copy2(AGENTIC / "driftpilot.yaml", tmp_path / "driftpilot.yaml")
    return tmp_path


@pytest.fixture
def use_parcelhub(monkeypatch: pytest.MonkeyPatch):
    """``use_parcelhub(version)``: route the prober to an in-process ParcelHub."""
    clients: list[TestClient] = []

    def _use(version: str = "v1") -> TestClient:
        app = create_app(version)

        def _make_client(api) -> TestClient:
            client = TestClient(app, base_url=BASE)
            clients.append(client)
            return client

        monkeypatch.setattr("driftpilot.probe.make_client", _make_client)
        return _make_client(None)

    yield _use
    for client in clients:
        client.close()


def switch(client: TestClient, version: str) -> None:
    client.post("/__admin/version", json={"version": version}).raise_for_status()


def import_module(path: Path):
    spec = importlib.util.spec_from_file_location(f"agentic_{path.stem}_{next(_COUNTER)}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def project_at(workdir: Path, use_parcelhub, run_cli, *versions: str):
    """Baseline = the first version, observed = the last (via the real CLI)."""
    provider = use_parcelhub(versions[0])
    config = workdir / "driftpilot.yaml"
    assert run_cli("snapshot", "-c", str(config)).exit_code == 0
    for version in versions[1:-1]:
        switch(provider, version)
        assert run_cli("snapshot", "-c", str(config), "--force").exit_code == 0
    switch(provider, versions[-1])
    assert run_cli("check", "-c", str(config)).exit_code == 1
    return SimpleNamespace(
        dir=workdir,
        config=config,
        provider=provider,
        dispatch=workdir / "shipdesk" / "dispatch.py",
        run=run_cli,
    )


@pytest.fixture
def project_v2(parcel_workdir, use_parcelhub, run_cli):
    return project_at(parcel_workdir, use_parcelhub, run_cli, "v1", "v2")


def replace_functions(path: Path, fixes: dict[str, str]) -> None:
    """Swap the named top-level functions of a module for new source (what a v2 fix leaves)."""
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    spans = [
        (node.lineno - 1, node.end_lineno, node.name)
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name in fixes
    ]
    for start, end, name in sorted(spans, reverse=True):
        lines[start:end] = [fixes[name]]
    path.write_text("".join(lines), encoding="utf-8")


@pytest.fixture
def project_v3(parcel_workdir, use_parcelhub, run_cli):
    """Baseline v2, observed v3: the app was already moved to v2 (as the demo does before v3)."""
    replace_functions(parcel_workdir / "shipdesk" / "dispatch.py", V2_FIXES)
    return project_at(parcel_workdir, use_parcelhub, run_cli, "v1", "v2", "v3")


def pipeline(workdir: Path):
    cfg = load_config(workdir / "driftpilot.yaml")
    store = ContractStore(cfg.state_dir)
    changes = []
    for baseline in store.all("baseline"):
        observed = store.load("observed", baseline.api, baseline.endpoint_id)
        changes += diff_contracts(baseline, observed)
    usage = scanner.scan(cfg)
    findings = classify(changes, usage, cfg)
    attach_suggestions(findings, usage, cfg)
    return cfg, findings, usage


def ok_runner(*args, **kwargs):
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def running_the_app(project):
    """A verify command that really runs the (fixed) app against the provider and compares."""

    def runner(command, **kwargs):
        module = import_module(project.dir / "shipdesk" / "dispatch.py")
        with TestClient(project.provider.app, base_url=BASE) as client:
            try:
                report = module.build_report(client)
            except Exception as exc:
                output = f"{type(exc).__name__}: {exc}"
                return SimpleNamespace(returncode=1, stdout=output, stderr="")
        if report != EXPECTED_REPORT:
            return SimpleNamespace(
                returncode=1,
                stdout=f"AssertionError: report {report} != expected {EXPECTED_REPORT}",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    return runner


# --------------------------------------------------------------------------- scripted models


def function_name_in(prompt: str) -> str:
    block = prompt.split("## The function to rewrite", 1)[1]
    return re.search(r"^def (\w+)\(", block, re.MULTILINE).group(1)


class ScriptedClient:
    """A model that answers by function name; a list gives one answer per request."""

    def __init__(self, answers: dict[str, str | list[str]]):
        self.answers = {
            name: ([answer] if isinstance(answer, str) else list(answer))
            for name, answer in answers.items()
        }
        self.prompts: list[str] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def _parse(self, **kwargs):
        prompt = kwargs["messages"][0]["content"]
        self.prompts.append(prompt)
        name = function_name_in(prompt)
        queue = self.answers[name]
        source = queue.pop(0) if len(queue) > 1 else queue[0]
        proposal = FixProposal(function_name=name, new_source=source, explanation=f"rewrote {name}")
        return SimpleNamespace(stop_reason="end_turn", parsed_output=proposal, stop_details=None)

    def factory(self):
        return self

    def names(self) -> list[str]:
        return [function_name_in(p) for p in self.prompts]


# --------------------------------------------------------------------------- the provider


def auth(version: str):
    return {"X-API-Key": KEY} if version in ("v1", "v2") else {"Authorization": f"Bearer {KEY}"}


def test_parcelhub_v1_shape():
    client = TestClient(create_app("v1"), base_url=BASE)
    first = client.get("/shipments", headers=auth("v1")).json()
    assert first["page"] == 1 and first["has_more"] is True
    shipment = first["data"][0]
    assert shipment["weight_kg"] == 1.2 and shipment["status"] == "delivered"
    assert shipment["destination"] == {"city": "Berlin", "country": "DE"}
    last = client.get("/shipments?page=3", headers=auth("v1")).json()
    assert len(last["data"]) == 1 and last["has_more"] is False


def test_parcelhub_v2_changes_names_units_and_structure():
    client = TestClient(create_app("v2"), base_url=BASE)
    shipment = client.get("/shipments", headers=auth("v2")).json()["data"][0]
    assert shipment["weight"] == {"value": 1200, "unit": "g"}  # grams, not kilograms
    assert shipment["state"] == "delivered"
    assert (shipment["destination_city"], shipment["destination_country"]) == ("Berlin", "DE")
    assert not {"weight_kg", "status", "destination"} & shipment.keys()


def test_parcelhub_v3_moves_auth_and_paging():
    client = TestClient(create_app("v3"), base_url=BASE)
    old = client.get("/shipments", headers=auth("v2"))
    assert old.status_code == 401 and old.json() == {"error": HEADER_AUTH_GONE}
    cursors, cursor = [], None
    while True:
        params = {"cursor": cursor} if cursor else {}
        body = client.get("/shipments", params=params, headers=auth("v3")).json()
        cursor = body["next_cursor"]
        cursors.append(cursor)
        if cursor is None:
            break
    assert cursors == ["c2", "c4", None]


def test_parcelhub_rejects_a_wrong_key_and_a_query_key():
    client = TestClient(create_app("v1"), base_url=BASE)
    assert client.get("/shipments", headers={"X-API-Key": "nope"}).status_code == 401
    assert client.get("/shipments", params={"api_key": KEY}).status_code == 401


def test_parcelhub_admin_switch():
    client = TestClient(create_app("v1"), base_url=BASE)
    assert client.post("/__admin/version", json={"version": "v2"}).json() == {"version": "v2"}
    assert client.get("/__admin/version").json() == {"version": "v2"}
    assert client.post("/__admin/version", json={"version": "v9"}).status_code == 422


# --------------------------------------------------------------------------- the app


def test_shipdesk_v1_report():
    module = import_module(AGENTIC / "shipdesk" / "dispatch.py")
    client = TestClient(create_app("v1"), base_url=BASE)
    assert module.build_report(client) == EXPECTED_REPORT


def test_shipdesk_breaks_on_v2_and_v3():
    module = import_module(AGENTIC / "shipdesk" / "dispatch.py")
    with pytest.raises(KeyError):
        module.build_report(TestClient(create_app("v2"), base_url=BASE))
    with pytest.raises(httpx.HTTPStatusError):
        module.build_report(TestClient(create_app("v3"), base_url=BASE))


def test_shipdesk_golden_usage(parcel_workdir):
    index = scanner.scan(load_config(parcel_workdir / "driftpilot.yaml"))
    assert not [r for r in index.reads if r.path is None]  # nothing the scanner cannot trace
    assert {r.path for r in index.reads} == {
        "$.data",
        "$.has_more",
        "$.data[].carrier",
        "$.data[].weight_kg",
        "$.data[].destination",
        "$.data[].destination.country",
        "$.data[].destination.city",
        "$.data[].status",
        "$.data[].tracking_number",
    }
    assert [(s.line, s.endpoint_id) for s in index.call_sites] == [(18, "list_shipments")]
    assert [(a.line, a.kwarg, a.key, a.literal) for a in index.auth_sites] == [
        (18, "headers", "X-API-Key", True)
    ]
    assert [(p.request_param, p.response_field) for p in index.pagination_sites] == [
        ("page", "$.has_more")
    ]


# --------------------------------------------------------------------------- what is found


def by_kind(findings):
    return {(f.change.kind, f.change.path): f for f in findings}


def test_v1_to_v2_needs_more_than_a_rename(project_v2):
    _cfg, findings, _usage = pipeline(project_v2.dir)
    found = by_kind(findings)
    rename = found[("field_renamed", "$.data[].status")]
    plan = (rename.severity, rename.fix.strategy, rename.fix.fixer)
    assert plan == ("BREAKING", "auto", "rename_key")
    assert rename.change.new_path == "$.data[].state"
    for path in ("$.data[].weight_kg", "$.data[].destination"):
        finding = found[("field_removed", path)]
        assert (finding.severity, finding.fix.strategy, finding.fix.fixer) == (
            "BREAKING",
            "assisted",
            "llm",
        )
    added = [f for f in findings if f.change.kind == "field_added"]
    assert len(added) == 3 and all(f.severity == "SAFE" for f in added)


def test_v2_to_v3_is_auth_and_paging(project_v3):
    _cfg, findings, _usage = pipeline(project_v3.dir)
    found = {f.change.kind: f for f in findings}
    assert set(found) == {"auth_changed", "pagination_changed"}
    auth, paging = found["auth_changed"].fix, found["pagination_changed"].fix
    assert (auth.strategy, auth.fixer) == ("auto", "auth_move")
    assert (paging.strategy, paging.fixer) == ("assisted", "pagination")


# --------------------------------------------------------------------------- fix --llm-only


def test_llm_only_hands_every_finding_to_the_model(project_v2):
    cfg, findings, usage = pipeline(project_v2.dir)
    client = ScriptedClient(V2_FIXES)
    outcome = run_fix(
        cfg, findings, usage, llm_only=True, llm_client_factory=client.factory,
        runner=running_the_app(project_v2),
    )  # fmt: skip
    assert not outcome.rolled_back and not outcome.remaining
    assert outcome.attempts == 1
    # one request per function, the auto-fixable rename included: no rule-based fixer ran
    assert sorted(client.names()) == sorted(V2_FIXES)
    open_labels_prompt = next(p for p in client.prompts if function_name_in(p) == "open_labels")
    assert "field_renamed" in open_labels_prompt and "field_removed" in open_labels_prompt
    rename = next(f for f in findings if f.change.kind == "field_renamed")
    assert outcome.notes[rename.id].startswith("fixed by openai/gpt-oss-120b")
    # the fixed app really works against the v2 API
    module = import_module(project_v2.dispatch)
    with TestClient(project_v2.provider.app, base_url=BASE) as live:
        assert module.build_report(live) == EXPECTED_REPORT
    assert (cfg.state_dir / "reports" / "fix.patch").read_text(encoding="utf-8").startswith("---")


def test_llm_only_with_a_dry_run_asks_nobody(project_v2):
    cfg, findings, usage = pipeline(project_v2.dir)

    def never():
        raise AssertionError("a dry run must not call the model")

    before = project_v2.dispatch.read_bytes()
    outcome = run_fix(cfg, findings, usage, llm_only=True, dry_run=True, llm_client_factory=never)
    assert project_v2.dispatch.read_bytes() == before
    assert outcome.applied == [] and outcome.remaining
    assert all("dry run" in note for note in outcome.notes.values())


def test_a_wrong_answer_is_retried_with_the_failing_output(project_v2):
    cfg, findings, usage = pipeline(project_v2.dir)
    answers = {**V2_FIXES, "weight_by_carrier": [NAIVE_WEIGHT, V2_FIXES["weight_by_carrier"]]}
    client = ScriptedClient(answers)
    outcome = run_fix(
        cfg, findings, usage, llm_only=True, llm_attempts=3, llm_client_factory=client.factory,
        runner=running_the_app(project_v2),
    )  # fmt: skip
    assert outcome.attempts == 2 and not outcome.rolled_back and not outcome.remaining
    weight_prompts = [p for p in client.prompts if function_name_in(p) == "weight_by_carrier"]
    assert len(weight_prompts) == 2
    assert "previous attempt" not in weight_prompts[0].lower()
    retry = weight_prompts[1]
    assert "previous attempt" in retry.lower()
    assert "4300" in retry  # the failing test output reached the model
    assert 'kilos = weight["value"]' in retry  # ... and so did the code that produced it
    module = import_module(project_v2.dispatch)
    with TestClient(project_v2.provider.app, base_url=BASE) as live:
        assert module.build_report(live) == EXPECTED_REPORT


def function_source(path: Path, name: str) -> str:
    source = path.read_text(encoding="utf-8")
    node = next(
        n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == name
    )
    return ast.get_source_segment(source, node) + "\n"


def test_a_finding_that_is_still_there_is_explained_to_the_model(project_v2):
    cfg, findings, usage = pipeline(project_v2.dir)
    untouched = function_source(project_v2.dispatch, "weight_by_carrier")  # still reads weight_kg
    client = ScriptedClient(
        {**V2_FIXES, "weight_by_carrier": [untouched, V2_FIXES["weight_by_carrier"]]}
    )
    outcome = run_fix(
        cfg, findings, usage, llm_only=True, llm_attempts=2, llm_client_factory=client.factory,
        runner=running_the_app(project_v2),
    )  # fmt: skip
    assert outcome.attempts == 2 and not outcome.rolled_back and not outcome.remaining
    retry = [p for p in client.prompts if function_name_in(p) == "weight_by_carrier"][1]
    assert "still" in retry and "$.data[].weight_kg" in retry and "dispatch.py:37" in retry


def test_without_retries_a_wrong_answer_rolls_everything_back(project_v2):
    cfg, findings, usage = pipeline(project_v2.dir)
    before = project_v2.dispatch.read_bytes()
    client = ScriptedClient({**V2_FIXES, "weight_by_carrier": NAIVE_WEIGHT})
    outcome = run_fix(
        cfg, findings, usage, llm_only=True, llm_attempts=1, llm_client_factory=client.factory,
        runner=running_the_app(project_v2),
    )  # fmt: skip
    assert outcome.rolled_back and outcome.attempts == 1
    assert project_v2.dispatch.read_bytes() == before  # byte for byte
    assert len(outcome.remaining) == 3  # the rename and both removals; SAFE ones never in play


def test_the_attempt_limit_comes_from_the_config(project_v2):
    cfg, findings, usage = pipeline(project_v2.dir)
    assert cfg.llm.attempts == 3
    client = ScriptedClient({**V2_FIXES, "weight_by_carrier": NAIVE_WEIGHT})  # never gets it right
    outcome = run_fix(
        cfg, findings, usage, llm_only=True, llm_client_factory=client.factory,
        runner=running_the_app(project_v2),
    )  # fmt: skip
    assert outcome.rolled_back and outcome.attempts == 3
    assert sum(function_name_in(p) == "weight_by_carrier" for p in client.prompts) == 3


def test_v3_auth_and_paging_by_the_model_alone(project_v3):
    cfg, findings, usage = pipeline(project_v3.dir)
    client = ScriptedClient(V3_FIX)
    outcome = run_fix(
        cfg, findings, usage, llm_only=True, llm_client_factory=client.factory,
        runner=running_the_app(project_v3),
    )  # fmt: skip
    assert not outcome.rolled_back and not outcome.remaining
    assert len(outcome.applied) == 2  # auth_changed and pagination_changed
    assert client.names() == ["fetch_shipments"]  # both findings, one request


def test_the_groq_adapter_drives_the_whole_pipeline(project_v2):
    """Request -> chat completion -> proposal -> gates, over a mocked Groq HTTP endpoint."""
    cfg, findings, usage = pipeline(project_v2.dir)
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        prompt = body["messages"][-1]["content"]
        name = function_name_in(prompt)
        content = json.dumps(
            {"function_name": name, "new_source": V2_FIXES[name], "explanation": f"fixed {name}"}
        )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    def factory():
        return groq.GroqClient(
            "gsk_TEST_KEY_0123456789",
            base_url="https://groq.test/openai/v1",
            transport=httpx.MockTransport(handler),
        )

    outcome = run_fix(
        cfg, findings, usage, llm_only=True, llm_client_factory=factory,
        runner=running_the_app(project_v2),
    )  # fmt: skip
    assert not outcome.rolled_back and not outcome.remaining
    assert {r["model"] for r in requests} == {"openai/gpt-oss-120b"}
    assert all("gsk_TEST_KEY" not in json.dumps(r) for r in requests)


# --------------------------------------------------------------------------- the CLI


def test_fix_llm_only_without_a_key_changes_nothing(project_v2, monkeypatch):
    monkeypatch.chdir(project_v2.dir)
    before = project_v2.dispatch.read_bytes()
    result = project_v2.run("fix", "--llm-only", "-c", str(project_v2.config))
    assert result.exit_code == 1
    assert "GROQ_API_KEY" in result.output
    assert "Traceback" not in result.output
    assert project_v2.dispatch.read_bytes() == before


def test_fix_help_lists_llm_only(run_cli):
    output = run_cli("fix", "--help").output
    assert "--llm-only" in output


# --------------------------------------------------------------------------- driftpilot pr


def git(directory: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=directory,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=check,
    )
    return result.stdout.strip()


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


@pytest.fixture
def git_project(project_v2):
    """The v1 -> v2 project inside a git repository whose first commit is the unfixed app."""
    directory = project_v2.dir
    git(directory, "init", "-q")
    git(directory, "symbolic-ref", "HEAD", "refs/heads/main")
    for key, value in (
        ("user.name", "Test"),
        ("user.email", "test@example.invalid"),
        ("core.autocrlf", "false"),
        ("commit.gpgsign", "false"),
    ):
        git(directory, "config", key, value)
    git(directory, "add", "-A")
    git(directory, "commit", "-q", "-m", "initial")
    project_v2.base = git(directory, "rev-parse", "HEAD")
    return project_v2


@pytest.fixture
def fixed_project(git_project):
    """The same repository after ``fix --llm-only`` rewrote the app (not committed)."""
    cfg, findings, usage = pipeline(git_project.dir)
    client = ScriptedClient(V2_FIXES)
    outcome = run_fix(
        cfg, findings, usage, llm_only=True, llm_client_factory=client.factory, runner=ok_runner
    )
    assert not outcome.remaining
    git_project.fix = SimpleNamespace(cfg=cfg, findings=findings, outcome=outcome)
    return git_project


class Recorder:
    """Runs git for real, but only records (and fakes) the calls that leave the machine."""

    def __init__(self, gh_missing: bool = False):
        self.calls: list[list[str]] = []
        self.gh_missing = gh_missing

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if args[0] == "gh" and self.gh_missing:
            raise FileNotFoundError("gh")
        if args[:2] == ["git", "push"] or args[0] == "gh":
            return SimpleNamespace(
                returncode=0, stdout="https://github.com/acme/shipdesk/pull/7\n", stderr=""
            )
        return subprocess.run(args, **kwargs)


@needs_git
def test_pr_puts_the_fix_on_a_branch_in_one_commit(fixed_project):
    result = fixed_project.run("pr", "-c", str(fixed_project.config))
    assert result.exit_code == 0, result.output
    directory = fixed_project.dir
    branch = git(directory, "rev-parse", "--abbrev-ref", "HEAD")
    assert re.fullmatch(r"driftpilot/parcelhub-[0-9a-f]{12}", branch)
    assert git(directory, "rev-parse", "main") == fixed_project.base  # main is untouched
    assert git(directory, "diff", "--name-only", "main", branch).split() == [
        "shipdesk/dispatch.py"
    ]
    assert git(directory, "rev-list", "--count", f"main..{branch}") == "1"
    assert git(directory, "log", "-1", "--format=%s").startswith("DriftPilot: fix parcelhub API")
    assert git(directory, "status", "--porcelain", "--untracked-files=no") == ""
    assert branch in result.output


@needs_git
def test_the_pr_body_explains_the_change_and_how_to_undo_it(fixed_project):
    assert fixed_project.run("pr", "-c", str(fixed_project.config)).exit_code == 0
    body = (fixed_project.dir / ".driftpilot" / "reports" / "pr-body.md").read_text("utf-8")
    for expected in (
        "field_renamed",
        "$.data[].weight_kg",
        "$.data[].destination",
        "git revert",
        "driftpilot accept",
        "pytest -q shipdesk",
        "weight[\"value\"] / 1000",  # the patch itself
    ):
        assert expected in body, expected


@needs_git
def test_the_pr_body_never_holds_a_secret(fixed_project):
    path = fixed_project.dispatch
    text = path.read_text(encoding="utf-8")
    marker = '"""Total weight in kilograms per carrier."""'
    assert marker in text
    path.write_text(text.replace(marker, f'"""Total weight per carrier. key={KEY}"""'))
    assert fixed_project.run("pr", "-c", str(fixed_project.config)).exit_code == 0
    body = (fixed_project.dir / ".driftpilot" / "reports" / "pr-body.md").read_text("utf-8")
    assert KEY not in body and "key=***" in body


@needs_git
def test_pr_commits_only_the_code_it_fixed(fixed_project):
    directory = fixed_project.dir
    config = fixed_project.config
    config.write_text(config.read_text(encoding="utf-8") + "# a local tweak\n", encoding="utf-8")
    assert fixed_project.run("pr", "-c", str(config)).exit_code == 0
    branch = git(directory, "rev-parse", "--abbrev-ref", "HEAD")
    assert git(directory, "diff", "--name-only", "main", branch).split() == [
        "shipdesk/dispatch.py"
    ]
    assert "driftpilot.yaml" in git(directory, "status", "--porcelain")  # still just modified


@needs_git
def test_pr_after_a_clean_recheck_uses_the_fix_record(fixed_project):
    """`check` after a good fix is clean and rewrites the drift report; the fix record remains."""
    fix = fixed_project.fix
    record = write_fix_record(
        fix.cfg, fix.findings, fix.outcome, generated_at="2026-12-16T09:30:00Z"
    )
    assert record == fix.cfg.state_dir / "reports" / "last-fix.json"
    assert fixed_project.run("check", "-c", str(fixed_project.config)).exit_code == 0  # clean now
    result = fixed_project.run("pr", "-c", str(fixed_project.config))
    assert result.exit_code == 0, result.output
    body = (fixed_project.dir / ".driftpilot" / "reports" / "pr-body.md").read_text("utf-8")
    assert "field_renamed" in body and "$.data[].weight_kg" in body
    assert "took 1 attempt(s)" in body


def test_the_fix_record_holds_what_was_kept_and_no_secret(fixed_project):
    fix = fixed_project.fix
    record = write_fix_record(
        fix.cfg, fix.findings, fix.outcome, generated_at="2026-12-16T09:30:00Z"
    )
    document = json.loads(record.read_text(encoding="utf-8"))
    assert document["schema_version"] == 1 and document["rolled_back"] is False
    assert len(document["applied"]) == 3
    assert {f["severity"] for f in document["applied"]} == {"BREAKING"}
    assert KEY not in record.read_text(encoding="utf-8")


@needs_git
def test_pr_refuses_a_fix_record_that_kept_nothing(fixed_project):
    fix = fixed_project.fix
    fix.outcome.applied = []
    fix.outcome.rolled_back = True
    write_fix_record(fix.cfg, fix.findings, fix.outcome, generated_at="2026-12-16T09:30:00Z")
    result = fixed_project.run("pr", "-c", str(fixed_project.config))
    assert result.exit_code == 2 and "kept no change" in result.output


@needs_git
def test_pr_commits_python_sources_only(git_project):
    """A tracked bytecode file that changed under code.paths must not ride along in the fix."""
    directory = git_project.dir
    cache = directory / "shipdesk" / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / "dispatch.cpython-314.pyc").write_bytes(b"old")
    git(directory, "add", "-f", "shipdesk/__pycache__/dispatch.cpython-314.pyc")
    git(directory, "commit", "-q", "-m", "oops: bytecode committed")
    cfg, findings, usage = pipeline(directory)
    client = ScriptedClient(V2_FIXES)
    run_fix(
        cfg, findings, usage, llm_only=True, llm_client_factory=client.factory, runner=ok_runner
    )
    (cache / "dispatch.cpython-314.pyc").write_bytes(b"new")  # as running the app would
    assert git_project.run("pr", "-c", str(git_project.config)).exit_code == 0
    branch = git(directory, "rev-parse", "--abbrev-ref", "HEAD")
    assert git(directory, "diff", "--name-only", "main", branch).split() == [
        "shipdesk/dispatch.py"
    ]


@needs_git
def test_pr_dry_run_touches_nothing(fixed_project):
    directory = fixed_project.dir
    result = fixed_project.run("pr", "-c", str(fixed_project.config), "--dry-run")
    assert result.exit_code == 0, result.output
    assert git(directory, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(directory, "rev-parse", "HEAD") == fixed_project.base
    assert "dispatch.py" in git(directory, "status", "--porcelain")
    assert (directory / ".driftpilot" / "reports" / "pr-body.md").exists()


@needs_git
def test_pr_needs_a_change_to_commit(git_project):
    result = git_project.run("pr", "-c", str(git_project.config))
    assert result.exit_code == 2
    assert "nothing to commit" in result.output
    assert git(git_project.dir, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_pr_needs_a_git_repository(project_v2):
    result = project_v2.run("pr", "-c", str(project_v2.config))
    assert result.exit_code == 2
    assert "git repository" in result.output


@needs_git
def test_pr_needs_a_report(parcel_workdir, use_parcelhub, run_cli):
    use_parcelhub("v1")
    config = parcel_workdir / "driftpilot.yaml"
    assert run_cli("snapshot", "-c", str(config)).exit_code == 0
    git(parcel_workdir, "init", "-q")
    result = run_cli("pr", "-c", str(config))
    assert result.exit_code == 2
    assert "driftpilot check" in result.output


@needs_git
def test_pr_refuses_a_bad_or_taken_branch_name(fixed_project):
    config = str(fixed_project.config)
    assert fixed_project.run("pr", "-c", config, "--branch", "bad name").exit_code == 2
    git(fixed_project.dir, "branch", "driftpilot/taken")
    taken = fixed_project.run("pr", "-c", config, "--branch", "driftpilot/taken")
    assert taken.exit_code == 2 and "already exists" in taken.output
    assert git(fixed_project.dir, "rev-parse", "--abbrev-ref", "HEAD") == "main"


@needs_git
def test_pr_refuses_when_something_else_is_staged(fixed_project):
    (fixed_project.dir / "notes.txt").write_text("unrelated", encoding="utf-8")
    git(fixed_project.dir, "add", "notes.txt")
    result = fixed_project.run("pr", "-c", str(fixed_project.config))
    assert result.exit_code == 2 and "staged" in result.output


@needs_git
def test_pr_push_opens_a_draft_pull_request(fixed_project):
    from driftpilot import pr

    cfg = load_config(fixed_project.config)
    recorder = Recorder()
    result = pr.create_pr(cfg, push=True, runner=recorder)
    assert result.pushed and result.url == "https://github.com/acme/shipdesk/pull/7"
    push = next(c for c in recorder.calls if c[:2] == ["git", "push"])
    assert push == ["git", "push", "-u", "origin", result.branch]
    gh = next(c for c in recorder.calls if c[0] == "gh")
    assert gh[:3] == ["gh", "pr", "create"] and "--draft" in gh
    assert gh[gh.index("--body-file") + 1] == str(result.body_path)
    assert not any("--force" in c or "-f" in c for c in recorder.calls)


@needs_git
def test_a_missing_gh_still_leaves_the_pushed_branch(fixed_project):
    from driftpilot import pr

    cfg = load_config(fixed_project.config)
    with pytest.raises(pr.PrError, match="gh"):
        pr.create_pr(cfg, push=True, runner=Recorder(gh_missing=True))
    assert git(fixed_project.dir, "rev-parse", "--abbrev-ref", "HEAD").startswith("driftpilot/")


def test_the_demo_script_asks_for_a_key_instead_of_failing(tmp_path):
    env = dict(os.environ, GROQ_API_KEY="")
    done = subprocess.run(
        [sys.executable, str(AGENTIC / "run_agentic_demo.py")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 2
    assert "GROQ_API_KEY" in done.stdout and "Traceback" not in done.stderr


def test_the_demo_sources_are_not_edited_by_a_fix(project_v2):
    """The fixes land in the tmp copy, never in demo/agentic (and PayFlow's demo is separate)."""
    before = {p: p.read_bytes() for p in (AGENTIC / "shipdesk").glob("*.py")}
    cfg, findings, usage = pipeline(project_v2.dir)
    client = ScriptedClient(V2_FIXES)
    run_fix(
        cfg, findings, usage, llm_only=True, llm_client_factory=client.factory, runner=ok_runner
    )
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.e2e
@pytest.mark.parametrize("dashboard", [False, True])
def test_shipdesk_full_demo_with_scripted_chat_server(tmp_path, dashboard):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    calls = []
    answers = {**V2_FIXES, **V3_FIX}

    class Chat(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name = function_name_in(body["messages"][-1]["content"])
            calls.append(name)
            proposal = dict(function_name=name, new_source=answers[name], explanation="fixture")
            choice = dict(finish_reason="stop", message=dict(content=json.dumps(proposal)))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(dict(choices=[choice])).encode())

    runner = tmp_path / "demo" / "agentic"
    shutil.copytree(AGENTIC, runner, ignore=shutil.ignore_patterns(".work", "__pycache__"))
    (tmp_path / ".env").write_text("GROQ_API_KEY=test-only", encoding="utf-8")
    args = [sys.executable, str(runner / "run_agentic_demo.py"), "--model", "fixture"]
    if dashboard:
        shutil.copytree(DEMO_DIR / "dashboard", runner.parent / "dashboard")
        args = [sys.executable, "-m", "demo.dashboard.server", "--worker"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Chat) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                args,
                cwd=tmp_path,
                env=dict({k: v for k, v in os.environ.items() if k != "GROQ_API_KEY"},
                         GROQ_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
                         NO_PROXY="127.0.0.1", PYTHONIOENCODING="utf-8"),
                capture_output=True, encoding="utf-8", timeout=480,
            )
        finally:
            server.shutdown()
            thread.join()
    assert result.returncode == 0, result.stdout + result.stderr
    assert set(calls) == set(answers)
    assert result.stdout.count("ShipDesk dispatch board") == 3
    assert result.stdout.count("dispatch output matches v1") >= 2
    if dashboard:
        from demo.dashboard.server import parse

        data = parse(result.stdout.splitlines())
        assert data["complete"] and data["checks"] == 28
        assert data["versions"]["v3"]["board"] == data["versions"]["v1"]["board"]
        assert data["versions"]["v2"]["patch"]
        assert "test-only" not in json.dumps(data)
