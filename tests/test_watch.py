"""Phase 8: the runtime watcher, webhook observation and `check --events` (CLAUDE.md 4.12)."""

from __future__ import annotations

import asyncio
import json
import logging
import textwrap
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import DEMO_CONFIG_YAML

from driftpilot import watch
from driftpilot.classify import Finding
from driftpilot.config import load_config
from driftpilot.contract import ContractStore
from driftpilot.diff import Change
from driftpilot.shape import infer_shape, merge_shapes
from driftpilot.usage import scan
from driftpilot.watch import instrument, instrument_async, observe, read_events

SECRET = "sk_live_RUNTIME_SECRET"
INVOICES = "/invoices"
QUERY = {"api_key": SECRET, "page": 1, "limit": 2}


def switch(provider, version: str) -> None:
    provider.post("/__admin/version", json={"version": version}).raise_for_status()


@pytest.fixture
def project(demo_workdir: Path, use_provider, run_cli, clean_env):
    """The demo project with a v1 baseline; the provider is on v1."""
    provider = use_provider("v1")
    config = demo_workdir / "driftpilot.yaml"
    assert run_cli("snapshot", "-c", str(config)).exit_code == 0
    return SimpleNamespace(
        dir=demo_workdir,
        config=config,
        provider=provider,
        events=demo_workdir / ".driftpilot" / "events.jsonl",
        run=run_cli,
    )


def page_of(provider, version: str, page: int = 1) -> dict:
    """What the PayFlow provider answers for one page, as a response body."""
    switch(provider, version)
    response = provider.get(INVOICES, params={"api_key": "demo-key", "page": page, "limit": 2})
    return response.json()


def watched(project, body, *, status: int = 200, text: str | None = None, **options):
    """An httpx client that answers every request with ``body``, instrumented."""

    def handler(request: httpx.Request) -> httpx.Response:
        if text is not None:
            return httpx.Response(status, text=text)
        return httpx.Response(status, json=body)

    client = httpx.Client(base_url="http://payflow.test", transport=httpx.MockTransport(handler))
    options.setdefault("api", "payflow")
    options.setdefault("events_path", project.events)
    return instrument(client, config=project.config, **options)


def fetch(client: httpx.Client, path: str = INVOICES, **kwargs) -> httpx.Response:
    return client.get(path, params=kwargs.pop("params", QUERY), **kwargs)


def kinds(event: dict) -> list[str]:
    return sorted(change["kind"] for change in event["changes"])


# --------------------------------------------------------------------------- the hook


def test_records_drift_event(project):
    body = page_of(project.provider, "v2")
    client = watched(project, body)
    response = fetch(client)
    assert response.json() == body  # the caller still reads the response as usual
    events = read_events(project.events)
    assert len(events) == 1
    event = events[0]
    assert set(event) == {
        "ts",
        "api",
        "endpoint_id",
        "method",
        "path_template",
        "status",
        "fingerprint",
        "changes",
    }
    assert (event["api"], event["endpoint_id"], event["method"]) == (
        "payflow",
        "list_invoices",
        "GET",
    )
    assert (event["path_template"], event["status"]) == (INVOICES, 200)
    assert {"field_renamed", "type_changed"} <= set(kinds(event))
    assert len(event["fingerprint"]) == 12
    changes = [Change.model_validate(c) for c in event["changes"]]  # real Change dicts
    renamed = next(c for c in changes if c.kind == "field_renamed")
    assert (renamed.path, renamed.new_path) == ("$.data[].amount", "$.data[].amount_due")


def test_no_event_when_matching(project):
    client = watched(project, page_of(project.provider, "v1"))
    assert fetch(client).status_code == 200
    assert read_events(project.events) == []
    assert not project.events.exists()


def test_dedup_within_and_across_instances(project):
    body = page_of(project.provider, "v2")
    client = watched(project, body)
    for _ in range(50):
        fetch(client)
    assert len(project.events.read_text(encoding="utf-8").splitlines()) == 1
    again = watched(project, body)  # a new process would do the same
    for _ in range(5):
        fetch(again)
    assert len(project.events.read_text(encoding="utf-8").splitlines()) == 1
    # a different drift is a different fingerprint
    other = dict(body, data=[{**row, "extra": 1, "number": [1]} for row in body["data"]])
    fetch(watched(project, other))
    assert len(project.events.read_text(encoding="utf-8").splitlines()) == 2


def test_unknown_endpoint_ignored(project):
    client = watched(project, page_of(project.provider, "v2"))
    assert fetch(client, "/customers").status_code == 200
    assert client.post(INVOICES, json={}).status_code == 200  # the baseline is for GET
    assert read_events(project.events) == []


def test_fail_open_bad_baseline(project, caplog):
    """S4: a corrupt baseline never breaks the application."""
    baseline = project.dir / ".driftpilot" / "baseline" / "payflow" / "list_invoices.json"
    baseline.write_text("{not json", encoding="utf-8")
    caplog.set_level(logging.WARNING, logger="driftpilot.watch")
    client = watched(project, page_of(project.provider, "v2"))
    assert fetch(client).json()["data"]  # requests work
    assert read_events(project.events) == []
    assert "watcher disabled" in caplog.text


def test_fail_open_missing_config(project, tmp_path):
    client = httpx.Client(
        base_url="http://payflow.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": 1})),
    )
    same = instrument(client, config=tmp_path / "nope.yaml")
    assert same is client and fetch(client).json() == {"ok": 1}


def test_fail_open_non_json_body(project):
    client = watched(project, None, text="<html>gateway</html>")
    response = fetch(client)
    assert response.text == "<html>gateway</html>"
    assert read_events(project.events) == []


def test_fail_open_unwritable_events_path(project, tmp_path):
    directory = tmp_path / "events_dir"
    directory.mkdir()
    body = page_of(project.provider, "v2")
    client = watched(project, body, events_path=directory)  # a directory, not a file
    response = fetch(client)
    assert response.status_code == 200 and response.json() == body


def test_a_failure_inside_the_hook_is_swallowed(project, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("internal bug")

    monkeypatch.setattr(watch, "infer_shape", explode)
    client = watched(project, page_of(project.provider, "v2"))
    assert fetch(client).status_code == 200


def test_event_contains_no_values(project):
    """S1, S3: no query secret, header value or payload value is ever written."""
    body = page_of(project.provider, "v2")
    body["data"][0]["customer_id"] = "cus_PRIVATE_VALUE"
    body["data"][0]["number"] = 7654321
    client = watched(project, body)
    client.get(
        INVOICES,
        params={**QUERY, "email": "ann@example.com"},
        headers={"Authorization": f"Bearer {SECRET}", "X-Trace": "trace-777"},
    )
    text = project.events.read_text(encoding="utf-8")
    assert text.strip()
    for value in (SECRET, "cus_PRIVATE_VALUE", "7654321", "ann@example.com", "trace-777", "1200"):
        assert value not in text
    # nor the hashes the baseline keeps of example values
    baseline = ContractStore(project.dir / ".driftpilot").load(
        "baseline", "payflow", "list_invoices"
    )
    hashes = {h for info in baseline.shape.paths.values() for h in info.example_hashes}
    assert hashes and not any(h in text for h in hashes)


def test_sample_rate_zero(project):
    client = watched(project, page_of(project.provider, "v2"), sample_rate=0.0)
    for _ in range(10):
        fetch(client)
    assert read_events(project.events) == []


def test_sample_rate_is_a_probability(project, monkeypatch):
    body = page_of(project.provider, "v2")
    monkeypatch.setattr(watch.random, "random", lambda: 0.9)
    skipped = watched(project, body, sample_rate=0.5)
    fetch(skipped)
    assert read_events(project.events) == []
    monkeypatch.setattr(watch.random, "random", lambda: 0.1)
    taken = watched(project, body, sample_rate=0.5)
    fetch(taken)
    assert len(read_events(project.events)) == 1


def test_optional_field_absence_not_reported(tmp_path, write_config, clean_env):
    """A field the baseline saw in only half of the rows may be missing from a response."""
    config = write_config(DEMO_CONFIG_YAML)
    cfg = load_config(config)
    docs = [{"data": [{"id": 1, "tip": 5}, {"id": 2}], "page": 1, "has_more": False}]
    shape = merge_shapes(*(infer_shape(d) for d in docs))
    assert shape.presence("$.data[].tip") == 0.5
    store = ContractStore(cfg.state_dir)
    from driftpilot.contract import AuthObservation, Contract, PaginationInfo

    store.save(
        "baseline",
        Contract(
            api="payflow",
            endpoint_id="list_invoices",
            method="GET",
            path="/invoices",
            status=200,
            shape=shape,
            auth=AuthObservation(placement="query", name="api_key"),
            pagination=PaginationInfo(style="none"),
            sample_count=1,
            observed_at="2026-12-16T09:30:00Z",
        ),
    )
    events = tmp_path / "events.jsonl"

    def handler(request):
        return httpx.Response(
            200, json={"data": [{"id": 1}, {"id": 2}], "page": 1, "has_more": False}
        )

    client = httpx.Client(base_url="http://payflow.test", transport=httpx.MockTransport(handler))
    instrument(client, config=config, api="payflow", events_path=events)
    fetch(client)
    assert read_events(events) == []  # `tip` is optional: absence is not drift

    # a field that is always present does count
    def handler2(request):
        return httpx.Response(200, json={"data": [{"tip": 1}], "page": 1, "has_more": False})

    client2 = httpx.Client(base_url="http://payflow.test", transport=httpx.MockTransport(handler2))
    instrument(client2, config=config, api="payflow", events_path=events)
    fetch(client2)
    (event,) = read_events(events)
    assert [(c["kind"], c["path"]) for c in event["changes"]] == [("field_removed", "$.data[].id")]


def test_added_fields_and_presence_drops_are_not_reported(project):
    body = page_of(project.provider, "v1")
    body["data"][0]["brand_new"] = "x"
    del body["data"][1]["memo"]  # half of the rows lose a field
    fetch(watched(project, body))
    assert read_events(project.events) == []


def test_became_nullable_and_status_changes_are_reported(project):
    body = page_of(project.provider, "v1")
    body["data"][0]["memo"] = None
    fetch(watched(project, body))
    (event,) = read_events(project.events)
    assert kinds(event) == ["became_nullable"]

    error = watched(project, {"error": "gone"}, status=404, events_path=project.dir / "e2.jsonl")
    fetch(error)
    (event,) = read_events(project.dir / "e2.jsonl")
    assert kinds(event) == ["status_changed"]  # the error body's shape is not compared
    assert event["status"] == 404


@pytest.mark.parametrize("status", [401, 403, 404, 410, 301])
def test_a_status_that_means_the_api_changed_is_reported(project, status):
    fetch(watched(project, {"error": "x"}, status=status))
    (event,) = read_events(project.events)
    assert kinds(event) == ["status_changed"] and event["status"] == status


@pytest.mark.parametrize("status", [408, 425, 429, 500, 502, 503, 504, 599])
def test_transient_errors_are_not_drift(project, status):
    """An outage or a rate limit is not a change of behavior, and an event would be re-reported
    by every `check --events` until the file is cleared."""
    fetch(watched(project, {"error": "try later"}, status=status))
    assert read_events(project.events) == []


def test_the_api_is_found_from_the_request_host(project, monkeypatch):
    monkeypatch.setenv("PAYFLOW_BASE_URL", "http://payflow.test")
    body = page_of(project.provider, "v2")
    client = httpx.Client(
        base_url="http://payflow.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)),
    )
    instrument(client, config=project.config, events_path=project.events)  # no api= given
    fetch(client)
    assert len(read_events(project.events)) == 1
    elsewhere = httpx.Client(
        base_url="http://other.example",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)),
    )
    other_events = project.dir / "other.jsonl"
    instrument(elsewhere, config=project.config, events_path=other_events)
    fetch(elsewhere)
    assert read_events(other_events) == []


TEMPLATE_CONFIG = DEMO_CONFIG_YAML.replace(
    "${PAYFLOW_BASE_URL:-http://127.0.0.1:8765}", "http://payflow.test/v1"
).replace(
    "        params: {page: 1, limit: 2}\n",
    "        params: {page: 1, limit: 2}\n      - id: get_invoice\n        path: /invoices/{id}\n"
    "        path_params: {id: in_1}\n",
)


def test_paths_are_matched_by_template_under_the_base_url_prefix(tmp_path, write_config, clean_env):
    config = write_config(TEMPLATE_CONFIG)
    cfg = load_config(config)
    one = {"id": "in_1", "number": "1001", "amount": 1200}
    from driftpilot.contract import AuthObservation, Contract, PaginationInfo

    ContractStore(cfg.state_dir).save(
        "baseline",
        Contract(
            api="payflow",
            endpoint_id="get_invoice",
            method="GET",
            path="/invoices/{id}",
            status=200,
            shape=infer_shape(one),
            auth=AuthObservation(placement="query", name="api_key"),
            pagination=PaginationInfo(style="none"),
            sample_count=1,
            observed_at="2026-12-16T09:30:00Z",
        ),
    )
    events = tmp_path / "events.jsonl"
    drifted = {"id": "in_1", "number": 1001, "amount": 1200}
    client = httpx.Client(
        base_url="http://payflow.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=drifted)),
    )
    instrument(client, config=cfg, api="payflow", events_path=events)  # a DriftConfig works too
    client.get("/invoices/in_999")  # outside the /v1 prefix: not this API's endpoint
    assert read_events(events) == []
    client.get("/v1/invoices/in_999?api_key=x")
    (event,) = read_events(events)
    assert event["endpoint_id"] == "get_invoice"
    assert event["path_template"] == "/invoices/{id}"  # never the real id
    assert "in_999" not in events.read_text(encoding="utf-8")


def test_existing_hooks_are_kept_and_events_default_to_the_state_dir(project):
    calls = []
    body = page_of(project.provider, "v2")
    client = httpx.Client(
        base_url="http://payflow.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)),
        event_hooks={"response": [lambda response: calls.append(response.status_code)]},
    )
    instrument(client, config=project.config, api="payflow")  # no events_path
    fetch(client)
    assert calls == [200]
    assert project.events.is_file() and len(read_events(project.events)) == 1


def test_async_client(project):
    body = page_of(project.provider, "v2")

    async def run():
        client = httpx.AsyncClient(
            base_url="http://payflow.test",
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)),
        )
        instrument_async(client, config=project.config, api="payflow", events_path=project.events)
        async with client:
            response = await client.get(INVOICES, params=QUERY)
            return response.json()

    assert asyncio.run(run()) == body
    (event,) = read_events(project.events)
    assert {"field_renamed", "type_changed"} <= set(kinds(event))


def test_read_events_skips_damaged_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"a": 1}\n\nnot json\n[1, 2]\n{"b": 2}\n', encoding="utf-8")
    assert read_events(path) == [{"a": 1}, {"b": 2}]
    assert read_events(tmp_path / "missing.jsonl") == []


# --------------------------------------------------------------------------- webhooks

WEBHOOK_CONFIG = DEMO_CONFIG_YAML.replace(
    "        params: {page: 1, limit: 2}\n",
    "        params: {page: 1, limit: 2}\n"
    "      - id: invoice_paid\n        kind: webhook\n        samples: [hooks/paid.json]\n"
    "        handler: consumer/hooks.py:on_paid\n",
)
SAMPLE = {"id": "in_1", "data": {"amount": 1200, "currency": "usd"}, "livemode": False}


@pytest.fixture
def webhook(demo_workdir, use_provider, run_cli, clean_env):
    use_provider("v1")
    (demo_workdir / "hooks").mkdir()
    (demo_workdir / "hooks" / "paid.json").write_text(json.dumps(SAMPLE), encoding="utf-8")
    (demo_workdir / "consumer" / "hooks.py").write_text(
        textwrap.dedent(
            """\
            def on_paid(payload):
                amount = payload["data"]["amount"]
                return "paid " + str(amount)
            """
        ),
        encoding="utf-8",
    )
    config = demo_workdir / "driftpilot.yaml"
    config.write_text(WEBHOOK_CONFIG, encoding="utf-8")
    assert run_cli("snapshot", "-c", str(config)).exit_code == 0
    return SimpleNamespace(
        dir=demo_workdir,
        config=config,
        events=demo_workdir / ".driftpilot" / "events.jsonl",
        run=run_cli,
    )


def test_observe_webhook(webhook):
    drifted = {"id": "in_1", "data": {"amount_due": 1200, "currency": "usd"}, "livemode": False}
    changes = observe(
        drifted,
        config=webhook.config,
        api="payflow",
        endpoint="invoice_paid",
        events_path=webhook.events,
    )
    assert [c.kind for c in changes] == ["field_renamed"]
    assert (changes[0].path, changes[0].new_path) == ("$.data.amount", "$.data.amount_due")
    (event,) = read_events(webhook.events)
    assert (event["endpoint_id"], event["path_template"], event["status"]) == (
        "invoice_paid",
        None,
        200,
    )
    assert kinds(event) == ["field_renamed"]
    # the same payload again is still reported to the caller, but logged once
    again = observe(
        drifted,
        config=webhook.config,
        api="payflow",
        endpoint="invoice_paid",
        events_path=webhook.events,
    )
    assert [c.kind for c in again] == ["field_renamed"]
    assert len(read_events(webhook.events)) == 1


def test_observe_matching_payload_and_garbage_never_raise(webhook):
    options = {"config": webhook.config, "api": "payflow", "events_path": webhook.events}
    assert observe(SAMPLE, endpoint="invoice_paid", **options) == []
    for garbage in (object(), {"a": object()}, {1: {2: {3: object()}}}, {"x": {1, 2}}):
        assert observe(garbage, endpoint="invoice_paid", **options) == []  # not JSON at all
    for undecodable in (b"\xff\xfe not json", b"", "text", "{broken", bytearray(b"[1,")):
        assert observe(undecodable, endpoint="invoice_paid", **options) == []
    for odd in (5, None, [], float("nan")):  # JSON, but not a payload object: that is drift
        changes = observe(odd, endpoint="invoice_paid", **options)
        expected = "became_nullable" if odd is None else "type_changed"
        assert [c.kind for c in changes] == [expected] and changes[0].path == "$"
    assert len(read_events(webhook.events)) == 4
    webhook.events.unlink()
    assert observe(SAMPLE, endpoint="nope", **options) == []
    assert observe(SAMPLE, endpoint="invoice_paid", config="missing.yaml", api="payflow") == []
    assert observe(SAMPLE, endpoint="list_invoices", **options) == []  # not a webhook
    assert read_events(webhook.events) == []


def test_observe_accepts_the_raw_body_a_web_framework_hands_over(webhook):
    """The usual webhook view has bytes, not a parsed dict: both must give the same answer."""
    options = {"config": webhook.config, "api": "payflow", "endpoint": "invoice_paid"}
    assert observe(json.dumps(SAMPLE).encode(), **options) == []
    assert observe(json.dumps(SAMPLE), **options) == []
    assert observe(bytearray(json.dumps(SAMPLE), "utf-8"), **options) == []
    drifted = {"id": "in_1", "data": {"amount_due": 1200, "currency": "usd"}, "livemode": False}
    for raw in (json.dumps(drifted), json.dumps(drifted).encode("utf-8")):
        changes = observe(raw, events_path=webhook.events, **options)
        assert [c.kind for c in changes] == ["field_renamed"]


def test_observe_does_not_raise_on_an_unwritable_events_path(webhook, tmp_path):
    changes = observe(
        {"id": "x"},
        config=webhook.config,
        api="payflow",
        endpoint="invoice_paid",
        events_path=tmp_path,
    )
    assert changes  # the drift is returned even though it could not be logged


def test_webhook_handler_usage(webhook):
    """The handler's first parameter is the payload: its reads are the webhook's usage."""
    cfg = load_config(webhook.config)
    usage = scan(cfg)
    reads = [r for r in usage.reads if r.endpoint_id == "invoice_paid"]
    paths = {r.path for r in reads}
    assert {"$.data", "$.data.amount"} <= paths
    amount = next(r for r in reads if r.path == "$.data.amount")
    assert (amount.api, amount.access, amount.context) == ("payflow", "subscript", "stored")
    assert ("payflow", "invoice_paid") in usage.used_endpoints()
    assert usage.warnings == []


def test_a_handler_that_is_missing_or_outside_the_code_paths_is_reported(webhook):
    cfg = load_config(webhook.config)
    (webhook.dir / "consumer" / "hooks.py").write_text("def other(payload):\n    pass\n")
    warnings = scan(cfg).warnings
    assert any("on_paid" in w for w in warnings)
    text = webhook.config.read_text(encoding="utf-8")
    webhook.config.write_text(
        text.replace("consumer/hooks.py:on_paid", "elsewhere/hooks.py:on_paid")
    )
    warnings = scan(load_config(webhook.config)).warnings
    assert any("elsewhere/hooks.py" in w and "code paths" in w for w in warnings)


def test_a_webhook_drift_that_the_handler_reads_is_breaking(webhook):
    sample = webhook.dir / "hooks" / "paid.json"
    sample.write_text(
        json.dumps(
            {"id": "in_1", "data": {"amount_due": 1200, "currency": "usd"}, "livemode": False}
        )
    )
    result = webhook.run("check", "-c", str(webhook.config))
    assert result.exit_code == 1, result.output
    report = json.loads((webhook.dir / ".driftpilot/reports/drift-report.json").read_text())
    (finding,) = [f for f in report["findings"] if f["change"]["endpoint_id"] == "invoice_paid"]
    assert finding["severity"] == "BREAKING"
    assert finding["usages"][0]["file"] == "consumer/hooks.py"


# --------------------------------------------------------------------------- check --events


def runtime_events(project, version: str = "v2") -> None:
    fetch(watched(project, page_of(project.provider, version)))


def load_findings(project) -> list[dict]:
    report = project.dir / ".driftpilot" / "reports" / "drift-report.json"
    return json.loads(report.read_text(encoding="utf-8"))["findings"]


def test_check_merges_events(project):
    """Drift seen in real traffic, before any probe sees it, becomes a runtime finding."""
    runtime_events(project)
    switch(project.provider, "v1")  # the probe still sees the old behavior
    result = project.run("check", "-c", str(project.config), "--events", str(project.events))
    assert result.exit_code == 1, result.output
    findings = load_findings(project)
    assert findings and {f["source"] for f in findings} == {"runtime"}
    by_kind = {f["change"]["kind"]: f for f in findings}
    assert {"field_renamed", "type_changed"} <= set(by_kind)
    assert by_kind["type_changed"]["severity"] == "BREAKING"
    assert by_kind["type_changed"]["fix"]["fixer"] == "type_coerce"
    assert by_kind["type_changed"]["usages"][0]["line"] == 36
    assert "runtime" in result.output
    markdown = (project.dir / ".driftpilot/reports/drift-report.md").read_text(encoding="utf-8")
    assert "**Source:** runtime" in markdown
    assert "`driftpilot fix` acts on what a probe sees" in markdown
    for finding in (Finding.model_validate(findings[0]),):
        assert finding.source == "runtime"

    without = project.run("check", "-c", str(project.config))
    assert without.exit_code == 0 and load_findings(project) == []  # events are opt-in


def test_the_probe_finding_wins_over_the_same_runtime_finding(project):
    runtime_events(project)
    switch(project.provider, "v2")
    result = project.run("check", "-c", str(project.config), "--events", str(project.events))
    assert result.exit_code == 1, result.output
    findings = load_findings(project)
    ids = [f["id"] for f in findings]
    assert len(ids) == len(set(ids))  # nothing twice
    assert {f["source"] for f in findings} == {"probe"}
    assert {"field_renamed", "type_changed"} <= {f["change"]["kind"] for f in findings}


def test_runtime_findings_only_add_what_the_probe_did_not_see(project):
    body = page_of(project.provider, "v1")
    body["data"][0]["memo"] = None  # seen in traffic only
    fetch(watched(project, body))
    switch(project.provider, "v2")
    project.run("check", "-c", str(project.config), "--events", str(project.events))
    by_source = {}
    for finding in load_findings(project):
        by_source.setdefault(finding["source"], []).append(finding["change"]["kind"])
    assert by_source["runtime"] == ["became_nullable"]
    assert "field_renamed" in by_source["probe"]


def test_stale_events_are_dropped_once_the_baseline_has_moved_on(project):
    runtime_events(project)
    switch(project.provider, "v2")
    assert project.run("check", "-c", str(project.config)).exit_code == 1
    assert project.run("accept", "-c", str(project.config)).exit_code == 0  # baseline is v2 now
    result = project.run("check", "-c", str(project.config), "--events", str(project.events))
    assert result.exit_code == 0, result.output  # the old events describe the old baseline
    assert load_findings(project) == []


def test_check_events_with_no_file_continues(project, tmp_path):
    result = project.run(
        "check", "-c", str(project.config), "--events", str(tmp_path / "none.jsonl")
    )
    assert result.exit_code == 0, result.output
    assert "no events" in result.output.lower()
    assert "only creates it when" in result.output.replace("\n", " ")


def test_check_events_ignores_damaged_and_foreign_lines(project):
    runtime_events(project)
    switch(project.provider, "v1")
    with project.events.open("a", encoding="utf-8") as handle:
        handle.write("garbage\n")
        handle.write(json.dumps({"changes": [{"kind": "nonsense"}, "text", 5]}) + "\n")
        handle.write(json.dumps({"changes": "not a list"}) + "\n")
    result = project.run("check", "-c", str(project.config), "--events", str(project.events))
    assert result.exit_code == 1, result.output
    assert {f["source"] for f in load_findings(project)} == {"runtime"}


def test_runtime_findings_contain_no_secret(project):
    runtime_events(project)
    switch(project.provider, "v1")
    project.run("check", "-c", str(project.config), "--events", str(project.events))
    for path in (project.dir / ".driftpilot").rglob("*"):
        if path.is_file():
            assert SECRET not in path.read_text(encoding="utf-8"), path
