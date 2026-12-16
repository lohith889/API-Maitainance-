"""Behaviors of phases 0-7 that no earlier test exercised (found with a coverage run).

Most of these are things the spec or the decisions log promise: a later page that fails does not
lose the pages already read, `accept` refuses a failed probe, a credential never reaches the
output of a failing verify command, the CLI survives a terminal that cannot show an arrow.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import DEMO_CONFIG_YAML

from driftpilot import fixers as fixers_module
from driftpilot.classify import classify
from driftpilot.config import ApiConfig, ConfigError, ProbeSettings, load_config
from driftpilot.diff import Change
from driftpilot.fixers import attach_suggestions, run_fix
from driftpilot.fixers.auth_move import plan as plan_auth
from driftpilot.fixers.edit import Edit, EditError, apply_edits, read_scanned
from driftpilot.probe import probe_all, probe_endpoint
from driftpilot.report import change_values, render_terminal
from driftpilot.shape import example_hash, infer_shape, parent_path
from driftpilot.usage import EndpointRef, scan, scan_source

# --------------------------------------------------------------------------- config, shape


def test_handler_is_only_valid_for_webhooks(clean_env, write_config):
    text = DEMO_CONFIG_YAML.replace(
        "        path: /invoices\n", "        path: /invoices\n        handler: hooks.py:on_paid\n"
    )
    with pytest.raises(ConfigError, match="handler"):
        load_config(write_config(text))


def test_an_unreadable_config_path_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError, match="config"):
        load_config(tmp_path)  # a directory, not a file


def test_a_quoted_key_that_is_not_closed_is_rejected():
    with pytest.raises(ValueError, match="quoted key"):
        parent_path('$["abc')


def test_a_negative_array_cap_is_rejected():
    with pytest.raises(ValueError, match="max_array_items"):
        infer_shape({"a": 1}, max_array_items=-1)


def test_example_hash_ignores_values_that_are_not_json_scalars():
    assert example_hash(object()) is None
    assert example_hash(b"bytes") is None


# --------------------------------------------------------------------------- reports


def make_change(kind: str, **kw) -> Change:
    return Change(id="0" * 12, api="payflow", endpoint_id="list_invoices", kind=kind, **kw)  # type: ignore[arg-type]


def test_report_words_for_presence_and_unauthenticated_auth():
    dropped = make_change("presence_dropped", path="$.tip", old=1.0, new=0.5)
    assert change_values(dropped) == "100% → 50%"
    assert change_values(dropped, "->") == "100% -> 50%"
    auth = make_change(
        "auth_changed",
        old={"placement": "none", "name": None, "scheme": None},
        new={"placement": "query", "name": "api_key", "scheme": None},
    )
    assert change_values(auth) == "none → query api_key"
    pages = make_change("pagination_changed", old={"style": "none"}, new="garbage")
    assert change_values(pages) == "none → none"


def test_terminal_cuts_a_long_usage_list(cfg_demo):
    import io

    from rich.console import Console
    from test_report import finding, usage

    many = finding(
        "field_removed",
        "BREAKING",
        old=["int"],
        usages=[usage(line=n) for n in range(1, 8)],
    )
    console = Console(record=True, width=120, file=io.StringIO(), force_terminal=False)
    render_terminal([many], console)
    text = console.export_text()
    assert "consumer/billing.py:1" in text and "consumer/billing.py:3" in text
    assert "consumer/billing.py:4" not in text
    assert "+4 more" in text


@pytest.fixture
def cfg_demo(clean_env, write_config):
    return load_config(write_config(DEMO_CONFIG_YAML))


def test_an_unauthenticated_api_that_starts_sending_a_credential(cfg_demo):
    from test_classify import auth_site, usage_of

    billing = cfg_demo.config_dir / "consumer" / "billing.py"
    old = {"placement": "none", "name": None, "scheme": None}
    new = {"placement": "query", "name": "api_key", "scheme": None}
    changed = make_change("auth_changed", old=old, new=new)
    (finding,) = classify(
        [changed], usage_of(billing, auth=[auth_site(billing, "params", "x")]), cfg_demo
    )
    assert finding.severity == "BREAKING"
    assert "none -> query api_key" in finding.fix.description


# --------------------------------------------------------------------------- the prober

PAGED_API = ApiConfig.model_validate(
    {
        "base_url": "http://payflow.test",
        "auth": {"value": "demo-key", "placement": "query", "name": "api_key"},
        "endpoints": [{"id": "list_invoices", "path": "/invoices", "params": {"page": 1}}],
    }
)


def probe_with(handler, api: ApiConfig = PAGED_API, max_pages: int = 5):
    client = httpx.Client(base_url="http://payflow.test", transport=httpx.MockTransport(handler))
    return probe_endpoint(
        "payflow",
        api,
        api.endpoints[0],
        ProbeSettings(delay_s=0, max_pages=max_pages),
        client=client,
        sleep=lambda _s: None,
    )


def first_page(request: httpx.Request) -> int:
    return int(request.url.params.get("page", "1"))


def page_body(page: int, *, more: bool = True) -> dict:
    return {"data": [{"id": page}], "page": page, "has_more": more}


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("connect", "page 2 failed"),
        ("http500", "HTTP 500"),
        ("html", "not JSON"),
    ],
)
def test_a_later_page_that_fails_keeps_the_pages_already_read(failure, expected, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        if first_page(request) == 1:
            return httpx.Response(200, json=page_body(1))
        if failure == "connect":
            raise httpx.ConnectError("boom demo-key", request=request)
        if failure == "http500":
            return httpx.Response(500, json={"error": "x"})
        return httpx.Response(200, text="<html>no</html>")

    caplog.set_level(logging.INFO, logger="driftpilot")
    result = probe_with(handler)
    contract = result.contract
    assert (contract.status, contract.error, contract.sample_count) == (200, None, 1)
    assert result.requests_made == 2
    assert "$.data[].id" in contract.shape.paths
    assert expected in caplog.text
    assert "demo-key" not in caplog.text and "demo-key" not in repr(result)


def test_a_provider_that_repeats_a_page_does_not_loop():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page_body(1))  # always page 1, always more

    result = probe_with(handler, max_pages=10)
    assert result.requests_made == 2 and result.contract.sample_count == 2


def test_offset_pagination_stops_at_the_total():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        seen.append(offset)
        items = [{"id": i} for i in range(offset, min(offset + 2, 5))]
        return httpx.Response(200, json={"data": items, "offset": offset, "limit": 2, "total": 5})

    api = ApiConfig.model_validate(
        {
            "base_url": "http://payflow.test",
            "auth": {"value": "demo-key", "placement": "query", "name": "api_key"},
            "endpoints": [{"id": "list_invoices", "path": "/invoices", "params": {"limit": 2}}],
        }
    )
    result = probe_with(handler, api, max_pages=10)
    pagination = result.contract.pagination
    assert (pagination.style, pagination.request_param) == ("offset", "offset")
    assert seen == [0, 2, 4] and result.contract.sample_count == 3


def test_an_alternative_that_fails_differently_does_not_stop_the_search():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("x-api-key") == "demo-key":
            return httpx.Response(200, json={"ok": True})
        if request.headers.get("authorization"):
            return httpx.Response(500, json={"error": "gateway"})
        return httpx.Response(401, json={"error": "no"})

    api = ApiConfig.model_validate(
        {
            "base_url": "http://payflow.test",
            "auth": {"value": "demo-key", "placement": "query", "name": "api_key"},
            "endpoints": [{"id": "ping", "path": "/ping"}],
        }
    )
    result = probe_with(handler, api)
    assert result.contract.status == 200
    assert (result.contract.auth.placement, result.contract.auth.name) == ("header", "X-API-Key")
    assert [a.split(" ")[-1] for a in result.auth_attempts] == ["401", "500", "200"]


def test_an_invalid_base_url_is_a_config_error(clean_env, write_config):
    text = DEMO_CONFIG_YAML.replace("${PAYFLOW_BASE_URL:-http://127.0.0.1:8765}", "http://[::1")
    cfg = load_config(write_config(text))
    with pytest.raises(ConfigError, match="base_url"):
        probe_all(cfg)


# --------------------------------------------------------------------------- the CLI


def switch(provider, version: str) -> None:
    provider.post("/__admin/version", json={"version": version}).raise_for_status()


@pytest.fixture
def project(demo_workdir: Path, use_provider, run_cli, clean_env):
    provider = use_provider("v1")
    config = demo_workdir / "driftpilot.yaml"
    assert run_cli("snapshot", "-c", str(config)).exit_code == 0
    return SimpleNamespace(
        dir=demo_workdir,
        config=config,
        provider=provider,
        state=demo_workdir / ".driftpilot",
        billing=demo_workdir / "consumer" / "billing.py",
        run=run_cli,
    )


def consumer_digest(project) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted((project.dir / "consumer").iterdir())
        if p.is_file()
    }


def test_snapshot_with_nothing_to_probe_says_so(demo_workdir, run_cli, clean_env):
    config = demo_workdir / "driftpilot.yaml"
    text = config.read_text(encoding="utf-8")
    config.write_text(
        text.replace("        method: GET\n", "        method: GET\n        probe: false\n")
    )
    result = run_cli("snapshot", "-c", str(config))
    assert result.exit_code == 0, result.output
    assert "nothing to snapshot" in result.output


def test_check_warns_about_a_baseline_it_cannot_compare(project):
    assert project.run("check", "-c", str(project.config)).exit_code == 0
    orphan = json.loads((project.state / "baseline/payflow/list_invoices.json").read_text())
    orphan["endpoint_id"] = "orphan"
    target = project.state / "baseline" / "payflow" / "orphan.json"
    target.write_text(json.dumps(orphan), encoding="utf-8")
    result = project.run("check", "-c", str(project.config), "--offline")
    assert result.exit_code == 0, result.output
    assert "payflow.orphan: no observed contract" in result.output


def test_check_warns_about_files_it_could_not_scan(project):
    (project.dir / "consumer" / "broken.py").write_bytes(b"def f(:\n")
    result = project.run("check", "-c", str(project.config))
    assert result.exit_code == 0, result.output
    assert "broken.py" in result.output


WEBHOOK_CONFIG = DEMO_CONFIG_YAML.replace(
    "        params: {page: 1, limit: 2}\n",
    "        params: {page: 1, limit: 2}\n"
    "      - id: invoice_paid\n        kind: webhook\n        samples: [hooks/paid.json]\n",
)


def test_check_compares_a_webhook_with_its_sample_files(
    demo_workdir, use_provider, run_cli, clean_env
):
    use_provider("v1")
    (demo_workdir / "hooks").mkdir()
    sample = demo_workdir / "hooks" / "paid.json"
    sample.write_text(json.dumps({"id": "in_1", "amount": 1200, "status": "paid"}))
    config = demo_workdir / "driftpilot.yaml"
    config.write_text(WEBHOOK_CONFIG, encoding="utf-8")
    assert run_cli("snapshot", "-c", str(config)).exit_code == 0
    assert (demo_workdir / ".driftpilot/baseline/payflow/invoice_paid.json").is_file()
    assert run_cli("check", "-c", str(config)).exit_code == 0

    sample.write_text(json.dumps({"id": "in_1", "amount_due": 1200, "status": "paid"}))
    result = run_cli("check", "-c", str(config))
    assert result.exit_code == 0, result.output  # nothing reads the webhook yet: SAFE
    report = json.loads((demo_workdir / ".driftpilot/reports/drift-report.json").read_text())
    hooks = [f for f in report["findings"] if f["change"]["endpoint_id"] == "invoice_paid"]
    assert [f["change"]["kind"] for f in hooks] == ["field_renamed"]
    assert hooks[0]["severity"] == "SAFE"


def test_accept_refuses_a_failed_probe(project):
    text = project.config.read_text(encoding="utf-8")
    project.config.write_text(text.replace("${PAYFLOW_API_KEY:-demo-key}", "wrong-key"))
    assert project.run("check", "-c", str(project.config)).exit_code == 0  # RISKY only
    baseline = project.state / "baseline" / "payflow" / "list_invoices.json"
    observed = project.state / "observed" / "payflow" / "list_invoices.json"
    before = baseline.read_bytes()
    assert json.loads(observed.read_text())["error"] == "auth_failed"
    result = project.run("accept", "-c", str(project.config))
    assert result.exit_code == 2
    assert "cannot accept payflow.list_invoices" in result.output.replace("\n", " ")
    assert baseline.read_bytes() == before and observed.is_file()
    assert not list((project.state / "history").glob("*/*/*.json"))


def test_fix_without_baselines_is_a_usage_error(demo_workdir, run_cli, clean_env):
    result = run_cli("fix", "-c", str(demo_workdir / "driftpilot.yaml"))
    assert result.exit_code == 2
    assert "driftpilot snapshot first" in result.output.replace("\n", " ")


def test_a_failing_verify_shows_its_output_without_the_credential(project):
    switch(project.provider, "v2")
    assert project.run("check", "-c", str(project.config)).exit_code == 1
    (project.dir / "verify_fail.py").write_text(
        'print("boom: the key was demo-key")\nraise SystemExit(1)\n', encoding="utf-8"
    )
    text = project.config.read_text(encoding="utf-8")
    old = 'test_command: "{python} -m pytest -q consumer"'
    project.config.write_text(text.replace(old, "test_command: '{python} verify_fail.py'"))
    before = consumer_digest(project)
    result = project.run("fix", "-c", str(project.config))
    assert result.exit_code == 1
    assert "boom: the key was ***" in result.output
    assert "demo-key" not in result.output
    assert consumer_digest(project) == before


@pytest.mark.parametrize("encoding", ["ascii", "cp1252"])
def test_the_cli_survives_a_terminal_that_cannot_show_an_arrow(project, encoding):
    switch(project.provider, "v2")
    assert project.run("check", "-c", str(project.config)).exit_code == 1
    env = {**os.environ, "PYTHONIOENCODING": encoding, "PYTHONUTF8": "0"}
    done = subprocess.run(
        [sys.executable, "-m", "driftpilot", "check", "-c", str(project.config), "--offline"],
        capture_output=True,
        env=env,
        cwd=project.dir,
    )
    assert done.returncode == 1, done.stderr.decode(errors="replace")
    assert b"Traceback" not in done.stderr and b"Error" not in done.stderr
    out = done.stdout.decode(encoding, errors="replace")
    assert "BREAKING" in out and "$.data[].amount_du" in out  # the 80-column table wraps it
    assert "->" in out and "→" not in out and "?" not in out.replace("\n", "")


def test_python_dash_m_reports_the_version_of_its_files(tmp_path):
    done = subprocess.run(
        [sys.executable, "-m", "driftpilot", "check", "-c", str(tmp_path / "none.yaml")],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2 and "config file not found" in done.stderr


# --------------------------------------------------------------------------- fixers


def write_consumer(cfg, name: str, source: str) -> Path:
    path = cfg.config_dir / "consumer" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(textwrap.dedent(source).encode("utf-8"))
    return path.resolve()


def test_edit_of_a_file_that_vanished_is_refused(cfg_demo):
    path = cfg_demo.config_dir / "consumer" / "gone.py"
    with pytest.raises(EditError, match="cannot read"):
        apply_edits(
            [Edit(path, 0, 0, b"x")],
            {path.resolve(): "0" * 64},
            allowed_roots=list(cfg_demo.code.paths),
        )
    assert read_scanned(path, {path: "0" * 64}) is None


def finding_pair(cfg, changes):
    usage = scan(cfg)
    findings = classify(changes, usage, cfg)
    attach_suggestions(findings, usage, cfg)
    return findings, usage


def rename_change() -> Change:
    return Change(
        id="r" * 12,
        api="payflow",
        endpoint_id="list_invoices",
        kind="field_renamed",
        path="$.data[].amount",
        new_path="$.data[].amount_due",
        old=["int"],
        new=["int"],
        confidence=0.9,
    )


RENAME_SOURCE = """\
    def f(client):
        for inv in client.get("/invoices").json()["data"]:
            return inv["amount"]
    """


def test_a_file_that_changes_between_planning_and_writing_is_not_touched(cfg_demo, monkeypatch):
    path = write_consumer(cfg_demo, "m.py", RENAME_SOURCE)
    findings, usage = finding_pair(cfg_demo, [rename_change()])
    before = path.read_bytes()

    def refuse(*args, **kwargs):
        raise EditError("m.py: changed since the scan; run the scan again")

    monkeypatch.setattr(fixers_module, "apply_edits", refuse)
    outcome = run_fix(cfg_demo, findings, usage, verify=False)
    assert outcome.applied == [] and outcome.rolled_back is False
    assert outcome.remaining == [findings[0].id]
    assert "not applied" in outcome.notes[findings[0].id]
    assert path.read_bytes() == before


def test_a_verify_command_that_cannot_start_rolls_back(cfg_demo):
    path = write_consumer(cfg_demo, "m.py", RENAME_SOURCE)
    findings, usage = finding_pair(cfg_demo, [rename_change()])
    before = path.read_bytes()

    def runner(command, **kwargs):
        raise OSError("no such shell")

    outcome = run_fix(cfg_demo, findings, usage, runner=runner)
    assert outcome.rolled_back and outcome.applied == []
    assert "could not run" in outcome.notes[findings[0].id]
    assert path.read_bytes() == before


def test_findings_with_no_automatic_fix_say_why(cfg_demo):
    write_consumer(cfg_demo, "m.py", RENAME_SOURCE)
    removed = Change(
        id="d" * 12,
        api="payflow",
        endpoint_id="list_invoices",
        kind="field_removed",
        path="$.data[].amount",
        old=["int"],
    )
    status = Change(
        id="s" * 12,
        api="payflow",
        endpoint_id="list_invoices",
        kind="status_changed",
        old=200,
        new=500,
    )
    findings, usage = finding_pair(cfg_demo, [removed, status])
    outcome = run_fix(cfg_demo, findings, usage, verify=False)
    assert outcome.applied == [] and set(outcome.remaining) == {removed.id, status.id}
    assert "--llm" in outcome.notes[removed.id]
    assert "no automatic fix" in outcome.notes[status.id]


def test_auth_move_in_a_client_constructor_that_spreads_other_options(cfg_demo):
    path = write_consumer(
        cfg_demo,
        "m.py",
        """\
        import httpx

        def make(extra):
            return httpx.Client(params={"api_key": KEY, **extra})

        def make_last(extra):
            return httpx.Client(params={**extra, "api_key": KEY})

        def use(client):
            return client.get("/invoices")
        """,
    )
    change = Change(
        id="a" * 12,
        api="payflow",
        endpoint_id="list_invoices",
        kind="auth_changed",
        old={"placement": "query", "name": "api_key", "scheme": None},
        new={"placement": "header", "name": "Authorization", "scheme": "Bearer"},
    )
    findings, usage = finding_pair(cfg_demo, [change])
    result = plan_auth(findings[0], usage, cfg_demo)
    assert result.skipped_reason is None
    from driftpilot.fixers.edit import splice

    new = splice(path.read_bytes(), result.edits).decode()
    assert 'httpx.Client(params={**extra}, headers={"Authorization": f"Bearer {KEY}"})' in new
    assert new.count('headers={"Authorization": f"Bearer {KEY}"}') == 2
    assert "api_key" not in new


def test_a_scan_that_cannot_read_a_file_warns_and_goes_on(cfg_demo, monkeypatch):
    good = write_consumer(cfg_demo, "good.py", RENAME_SOURCE)
    bad = write_consumer(cfg_demo, "bad.py", RENAME_SOURCE)
    real = Path.read_bytes

    def flaky(self):
        if self == bad:
            raise PermissionError(13, "Permission denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    index = scan(cfg_demo)
    assert [p.name for p in index.file_hashes] == [good.name]
    assert any("bad.py" in w and "cannot read" in w for w in index.warnings)


def test_a_file_too_deep_to_analyse_is_skipped_with_a_warning(monkeypatch):
    from driftpilot import usage as usage_module

    def boom(self):
        raise RecursionError

    monkeypatch.setattr(usage_module._FileScanner, "run", boom)
    index = scan_source(
        b'c.get("/invoices")\n',
        Path("deep.py"),
        [EndpointRef("payflow", "list_invoices", "GET", "/invoices")],
        {},
    )
    assert index.call_sites == [] and index.file_hashes == {}
    assert any("deep.py" in w and "too deeply nested" in w for w in index.warnings)


# --------------------------------------------------------------------------- usage flows

ENDPOINTS = [EndpointRef("payflow", "list_invoices", "GET", "/invoices")]
LOSS_HEAD = "import json, itertools\n\ndef f(c, i):\n    rows = c.get('/invoices').json()['data']\n"


def read_paths(body: str) -> tuple[set[str], list]:
    source = LOSS_HEAD + textwrap.indent(textwrap.dedent(body), "    ")
    index = scan_source(source.encode(), Path("m.py"), ENDPOINTS, {})
    assert index.warnings == []
    unresolved = [r for r in index.reads if r.path is None]
    return {r.path for r in index.reads if r.path}, unresolved


@pytest.mark.parametrize(
    ("name", "body", "path"),
    [
        ("pop() with no argument", "x = rows.pop()\nx['amount']", "$.data[].amount"),
        ("pop(0)", "x = rows.pop(0)\nx['amount']", "$.data[].amount"),
        (
            "pop() on a python list",
            "lst = [rows[0]]\nx = lst.pop()\nx['amount']",
            "$.data[].amount",
        ),
        (
            "json.loads(resp.read())",
            "r = c.get('/invoices')\nb = json.loads(r.read())\nb['data'][0]['amount']",
            "$.data[].amount",
        ),
        (
            "a list built by map(lambda)",
            "ids = list(map(lambda i: i['sub'], rows))\nfor s in ids:\n    s['x']",
            "$.data[].sub.x",
        ),
        ("dict(key=value)", "inv = rows[0]\nd = dict(k=inv)\nd['k']['amount']", "$.data[].amount"),
        (
            "indexing a list of pairs",
            "p = list(enumerate(rows))\np[0][1]['amount']",
            "$.data[].amount",
        ),
        (
            "max of several with a key",
            "a, b = rows[0], rows[1]\nm = max(a, b, key=lambda x: x['amount'])",
            "$.data[].amount",
        ),
        (
            "takewhile",
            "for inv in itertools.takewhile(lambda x: x['ok'], rows):\n    inv['amount']",
            "$.data[].amount",
        ),
        (
            "takewhile with a lambda",
            "list(itertools.takewhile(lambda x: x['amount'], rows))",
            "$.data[].amount",
        ),
    ],
)
def test_more_value_flows_are_tracked(name, body, path):
    found, unresolved = read_paths(body)
    assert path in found, f"{name}: the read of {path} was lost (got {sorted(found)})"
    assert unresolved == [], name


def test_pop_with_a_variable_index_is_reported_not_lost():
    found, unresolved = read_paths("x = rows.pop(i)\nx['amount']")
    assert "$.data[].amount" not in found
    assert [(r.reason, r.lost_path) for r in unresolved] == [("dynamic_key", "$.data")]


def test_a_decimal_cast_through_a_module_is_a_numeric_cast():
    source = (
        b"import decimal\n\n"
        b"def f(c):\n"
        b"    for inv in c.get('/invoices').json()['data']:\n"
        b"        decimal.Decimal(inv['amount'])\n"
    )
    index = scan_source(source, Path("m.py"), ENDPOINTS, {})
    (read,) = [r for r in index.reads if r.path == "$.data[].amount"]
    assert read.context == "numeric_cast"
