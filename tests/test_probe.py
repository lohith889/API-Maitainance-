"""Phase 2: the canary prober, webhook snapshots and the ``snapshot`` command."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import httpx
import pytest
from conftest import DEMO_CONFIG_YAML

import driftpilot.probe as probe_module
from driftpilot import __version__
from driftpilot.config import (
    ApiConfig,
    ConfigError,
    EndpointConfig,
    ProbeSettings,
    load_config,
)
from driftpilot.contract import AuthObservation, ContractStore, PaginationInfo
from driftpilot.probe import (
    ProbeResult,
    make_client,
    probe_all,
    probe_endpoint,
    snapshot_webhook,
)
from driftpilot.shape import Shape

SECRET = "sk_test_SECRET123"
EMPTY_SHAPE = Shape(samples=0, paths={})
PAGE_STYLE = PaginationInfo(style="page", request_param="page", response_field="$.has_more")
CURSOR_STYLE = PaginationInfo(
    style="cursor", request_param="cursor", response_field="$.next_cursor"
)
QUERY_AUTH = AuthObservation(placement="query", name="api_key")
BEARER_AUTH = AuthObservation(placement="header", name="Authorization", scheme="Bearer")
INVOICES_EP = {"id": "list_invoices", "path": "/invoices", "params": {"page": 1, "limit": 2}}


@pytest.fixture(autouse=True)
def _default_key(clean_env):
    """The provider and the configs agree on the default key unless a test changes it."""


def make_api(
    *,
    secret: str | None = "demo-key",
    placement: str = "query",
    name: str = "api_key",
    scheme: str | None = None,
    alternatives: list[dict] | None = None,
    endpoints: list[dict] | None = None,
    base_url: str = "http://payflow.test",
) -> ApiConfig:
    auth: dict = {"value": secret, "placement": placement, "name": name, "scheme": scheme}
    if alternatives is not None:
        auth["alternatives"] = alternatives
    return ApiConfig.model_validate(
        {"base_url": base_url, "auth": auth, "endpoints": endpoints or [INVOICES_EP]}
    )


def run_probe(
    client: httpx.Client,
    api: ApiConfig | None = None,
    *,
    endpoint: EndpointConfig | None = None,
    settings: ProbeSettings | None = None,
    sleeps: list | None = None,
) -> ProbeResult:
    api = api if api is not None else make_api()
    return probe_endpoint(
        "payflow",
        api,
        endpoint if endpoint is not None else api.endpoints[0],
        settings if settings is not None else ProbeSettings(delay_s=0),
        client=client,
        sleep=sleeps.append if sleeps is not None else (lambda seconds: None),
    )


def record_requests(client: httpx.Client) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    client.event_hooks["request"].append(seen.append)
    return seen


def mock_client(handler, base_url: str = "http://api.test") -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), base_url=base_url)


def assert_no_secret(*texts: str) -> None:
    for text in texts:
        assert SECRET not in text


# --------------------------------------------------------------------------- the demo provider


def test_probe_v1_contract(provider):
    client = provider("v1")
    seen = record_requests(client)
    sleeps: list[float] = []
    result = run_probe(client, settings=ProbeSettings(delay_s=0.2), sleeps=sleeps)
    contract = result.contract

    assert contract.status == 200 and contract.error is None
    assert (contract.api, contract.endpoint_id) == ("payflow", "list_invoices")
    assert (contract.method, contract.path) == ("GET", "/invoices")
    assert contract.shape.paths["$.data[].amount"].type_counts == {"int": 5}
    assert contract.shape.paths["$.data[].number"].type_counts == {"str": 5}
    assert contract.pagination == PAGE_STYLE
    assert contract.auth == QUERY_AUTH
    assert contract.sample_count == 3
    assert contract.shape.samples == 3
    assert result.requests_made == 3
    assert result.auth_attempts == ["query:api_key → 200"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", contract.observed_at)

    assert [r.url.params["page"] for r in seen] == ["1", "2", "3"]
    assert all(r.url.params["limit"] == "2" for r in seen)
    assert all(r.url.params["api_key"] == "demo-key" for r in seen)
    assert sleeps == [0.2, 0.2]  # between requests, not before the first


def test_probe_respects_max_pages(provider):
    client = provider("v1")
    seen = record_requests(client)
    result = run_probe(client, settings=ProbeSettings(delay_s=0, max_pages=2))
    assert result.requests_made == 2
    assert result.contract.sample_count == 2
    assert result.contract.shape.paths["$.data[].amount"].type_counts == {"int": 4}
    assert [r.url.params["page"] for r in seen] == ["1", "2"]

    single = run_probe(provider("v1"), settings=ProbeSettings(delay_s=0, max_pages=1))
    assert single.requests_made == 1
    assert single.contract.pagination == PAGE_STYLE  # still detected from the first page


def test_probe_v3_detects_auth_move(provider):
    client = provider("v3")
    seen = record_requests(client)
    result = run_probe(client)  # configured: query api_key, as in the demo config

    assert result.contract.error is None and result.contract.status == 200
    assert result.contract.auth == BEARER_AUTH
    assert result.auth_attempts[0] == "query:api_key → 401"
    assert result.auth_attempts == ["query:api_key → 401", "header:Authorization(Bearer) → 200"]
    assert len(result.auth_attempts) <= 6
    assert result.requests_made == 4  # one rejected attempt + three pages
    assert result.contract.sample_count == 3
    # Once a placement wins, every later page uses it, and only it.
    for request in seen[1:]:
        assert request.headers["Authorization"] == "Bearer demo-key"
        assert "api_key" not in request.url.params


def test_probe_v3_detects_cursor_pagination(provider):
    client = provider("v3")
    seen = record_requests(client)
    api = make_api(placement="header", name="Authorization", scheme="Bearer")
    result = run_probe(client, api)

    contract = result.contract
    assert contract.pagination == CURSOR_STYLE
    assert contract.pagination.style == "cursor"
    assert contract.pagination.request_param == "cursor"
    assert contract.pagination.response_field == "$.next_cursor"
    assert result.requests_made == 3
    assert contract.sample_count == 3
    assert [r.url.params.get("cursor") for r in seen] == [None, "c2", "c4"]
    assert contract.shape.paths["$.data[].amount_due"].type_counts == {"int": 5}
    assert contract.shape.paths["$.next_cursor"].types == frozenset({"str", "null"})
    assert result.auth_attempts == ["header:Authorization(Bearer) → 200"]


def test_probe_auth_failure(provider):
    result = run_probe(provider("v1"), make_api(secret="wrong-key"))
    contract = result.contract
    assert contract.error == "auth_failed"
    assert contract.status == 401
    assert contract.shape == EMPTY_SHAPE
    assert contract.sample_count == 0
    assert contract.pagination == PaginationInfo(style="none")
    # Configured placement, then each differing default alternative.
    assert result.auth_attempts == [
        "query:api_key → 401",
        "header:Authorization(Bearer) → 401",
        "header:X-API-Key → 401",
        "query:access_token → 401",
    ]
    assert result.requests_made == 4


def test_probe_auth_attempts_capped_at_six():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(403, json={"error": "nope"})

    alternatives = [{"placement": "header", "name": f"X-Key-{i}"} for i in range(10)]
    result = run_probe(mock_client(handler), make_api(alternatives=alternatives))
    assert len(seen) == 6
    assert result.requests_made == 6
    assert len(result.auth_attempts) == 6
    assert result.contract.error == "auth_failed" and result.contract.status == 403


def test_probe_unauthenticated(provider):
    # No secret configured: nothing to try after a 401, and no attempts are listed.
    result = run_probe(provider("v1"), make_api(secret=None))
    assert result.contract.error == "auth_failed"
    assert result.contract.status == 401
    assert result.auth_attempts == []
    assert result.requests_made == 1

    def handler(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers and not request.url.query
        return httpx.Response(200, json={"ok": True})

    open_endpoint = make_api(secret=None, endpoints=[{"id": "x", "path": "/x"}])
    open_api = run_probe(mock_client(handler), open_endpoint)
    assert open_api.contract.auth == AuthObservation(placement="none")
    assert open_api.contract.error is None


# --------------------------------------------------------------------------- failures


def test_probe_connection_error(caplog):
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)

    result = run_probe(mock_client(handler), make_api(secret=SECRET))
    assert result.contract.status is None
    assert result.contract.error == "connection_error"
    assert result.contract.shape == EMPTY_SHAPE
    assert result.requests_made == 1
    assert "list_invoices" in caplog.text and "ConnectError" in caplog.text
    assert_no_secret(
        repr(result),
        result.contract.model_dump_json(),
        json.dumps(result.auth_attempts),
        caplog.text,
    )


def test_probe_timeout_is_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    result = run_probe(mock_client(handler))
    assert result.contract.status is None and result.contract.error == "connection_error"


def test_probe_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    result = run_probe(mock_client(handler))
    assert result.contract.error == "http_error"
    assert result.contract.status == 500
    assert result.contract.shape == EMPTY_SHAPE
    assert result.requests_made == 1  # alternatives are only tried after a 401/403


def test_probe_non_json():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<html><body>Maintenance</body></html>")

    result = run_probe(mock_client(handler))
    assert result.contract.error == "non_json"
    assert result.contract.status == 200
    assert result.contract.shape == EMPTY_SHAPE
    assert result.contract.sample_count == 0


def test_probe_later_page_failure_keeps_earlier_pages():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "1":
            return httpx.Response(200, json={"data": [{"id": 1}], "page": 1, "has_more": True})
        return httpx.Response(500)

    result = run_probe(mock_client(handler))
    assert result.contract.error is None and result.contract.status == 200
    assert result.contract.sample_count == 1
    assert result.requests_made == 2
    assert result.contract.pagination == PAGE_STYLE


# --------------------------------------------------------------------------- selection (S2)


UNSAFE_CONFIG = """\
version: 1
probe: {delay_s: 0}
apis:
  shop:
    base_url: http://api.test
    endpoints:
      - {id: list_orders, path: /orders}
      - {id: create_order, method: POST, path: /orders}
      - {id: delete_order, method: DELETE, path: "/orders/{id}", path_params: {id: o_1}}
      - {id: peek_orders, method: HEAD, path: /orders}
      - {id: skipped_order, path: /orders/skip, probe: false}
      - {id: order_paid, kind: webhook, samples: [paid.json]}
code: {paths: [src]}
"""


def test_probe_skips_unsafe_methods(write_config, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="driftpilot.probe")
    (tmp_path / "paid.json").write_text('{"id": 1}', encoding="utf-8")
    cfg = load_config(write_config(UNSAFE_CONFIG))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"orders": []})

    def factory(api: ApiConfig) -> httpx.Client:
        return mock_client(handler, base_url=api.base_url)

    results = probe_all(cfg, client_factory=factory)
    assert [(r.method, r.url.path) for r in seen] == [("GET", "/orders"), ("HEAD", "/orders")]
    assert [r.contract.endpoint_id for r in results] == ["list_orders", "peek_orders"]
    for skipped in ("create_order", "delete_order", "skipped_order", "order_paid"):
        assert skipped in caplog.text

    seen.clear()
    cfg.probe.allow_unsafe_methods = True
    results = probe_all(cfg, client_factory=factory)
    assert [(r.method, r.url.path) for r in seen] == [
        ("GET", "/orders"),
        ("POST", "/orders"),
        ("DELETE", "/orders/o_1"),
        ("HEAD", "/orders"),
    ]
    assert "skipped_order" not in {r.contract.endpoint_id for r in results}


def test_probe_all_filters_and_uses_module_make_client(clean_env, write_config, use_provider):
    cfg = load_config(write_config(DEMO_CONFIG_YAML))
    use_provider("v1")  # monkeypatches driftpilot.probe.make_client
    (result,) = probe_all(cfg)
    assert result.contract.status == 200 and result.contract.sample_count == 3

    assert len(probe_all(cfg, only_api="payflow", only_endpoint="list_invoices")) == 1
    with pytest.raises(ConfigError, match="nope"):
        probe_all(cfg, only_api="nope")
    with pytest.raises(ConfigError, match="missing_endpoint"):
        probe_all(cfg, only_endpoint="missing_endpoint")


def test_make_client():
    api = make_api(base_url="https://api.example.com/v1")
    api.timeout_s = 4.5
    with make_client(api) as client:
        assert str(client.base_url) == "https://api.example.com/v1/"
        assert client.timeout.read == 4.5 and client.timeout.connect == 4.5
        assert client.headers["User-Agent"] == f"driftpilot/{__version__}"
        assert client.follow_redirects is False


# --------------------------------------------------------------------------- pagination rules


def test_probe_link_header_pagination():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        page = int(request.url.params.get("page", "1"))
        headers = {}
        if page == 1:
            headers["Link"] = '<http://api.test/things?page=2>; rel="next"'
        elif page == 2:
            headers["Link"] = '</things?page=3>; rel="next", </things?page=1>; rel="prev"'
        return httpx.Response(200, json={"things": [{"page": page}]}, headers=headers)

    api = make_api(endpoints=[{"id": "things", "path": "/things"}])
    result = run_probe(mock_client(handler), api)

    assert result.contract.pagination == PaginationInfo(
        style="link", request_param=None, response_field="header:Link"
    )
    assert result.requests_made == 3 and result.contract.sample_count == 3
    assert [r.url.params.get("page") for r in seen] == [None, "2", "3"]
    # The followed URLs still carry the (query) auth.
    assert all(r.url.params["api_key"] == "demo-key" for r in seen)


def test_probe_link_to_another_origin_not_followed():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        link = '<https://evil.example/steal?page=2>; rel="next"'
        return httpx.Response(200, json={"things": []}, headers={"Link": link})

    api = make_api(secret=SECRET, endpoints=[{"id": "things", "path": "/things"}])
    result = run_probe(mock_client(handler), api)
    assert len(seen) == 1  # the secret is never sent to another host
    assert result.contract.pagination.style == "link"


def test_probe_cursor_variants():
    tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("page_token")
        tokens.append(token)
        nxt = {None: "t2", "t2": "t3", "t3": None}[token]
        return httpx.Response(200, json={"items": [1], "next_page_token": nxt})

    result = run_probe(mock_client(handler), make_api(endpoints=[{"id": "x", "path": "/x"}]))
    assert result.contract.pagination == PaginationInfo(
        style="cursor", request_param="page_token", response_field="$.next_page_token"
    )
    assert tokens == [None, "t2", "t3"]

    def cursor_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [], "cursor": None})

    plain_api = make_api(endpoints=[{"id": "x", "path": "/x"}])
    plain = run_probe(mock_client(cursor_handler), plain_api)
    assert plain.contract.pagination == PaginationInfo(
        style="cursor", request_param="cursor", response_field="$.cursor"
    )
    assert plain.requests_made == 1  # a null cursor means there is no next page


def test_probe_offset_pagination():
    offsets: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raw = request.url.params.get("offset")
        offsets.append(raw)
        start = int(raw or 0)
        items = list(range(start, min(start + 2, 5)))
        return httpx.Response(200, json={"items": items, "offset": start, "total": 5})

    ep = {"id": "x", "path": "/x", "params": {"limit": 2}}
    settings = ProbeSettings(delay_s=0, max_pages=5)
    result = run_probe(mock_client(handler), make_api(endpoints=[ep]), settings=settings)
    assert result.contract.pagination == PaginationInfo(
        style="offset", request_param="offset", response_field="$.offset"
    )
    assert offsets == [None, "2", "4"]  # 4 + 1 item = 5 = total, so it stops
    assert result.contract.sample_count == 3


def test_probe_page_rule_needs_page_param_or_key():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [1], "has_more": True})

    api = make_api(endpoints=[{"id": "x", "path": "/x"}])  # no page param, no page key
    result = run_probe(mock_client(handler), api)
    assert result.contract.pagination == PaginationInfo(style="none")
    assert result.requests_made == 1


def test_probe_pagination_none_when_disabled(provider):
    api = make_api(endpoints=[{**INVOICES_EP, "pagination": "none"}])
    result = run_probe(provider("v1"), api)
    assert result.requests_made == 1
    assert result.contract.pagination == PaginationInfo(style="none")


def test_probe_root_array_is_not_paginated():
    def handler(request: httpx.Request) -> httpx.Response:
        link = '<http://api.test/x?page=2>; rel="next"'
        return httpx.Response(200, json=[{"id": 1}], headers={"Link": link})

    result = run_probe(mock_client(handler), make_api(endpoints=[{"id": "x", "path": "/x"}]))
    assert result.contract.pagination == PaginationInfo(style="none")
    assert result.requests_made == 1
    assert result.contract.shape.paths["$[].id"].type_counts == {"int": 1}


# --------------------------------------------------------------------------- requests


def test_probe_path_params_and_headers():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "in 1/x"})

    ep = {
        "id": "get_invoice",
        "path": "/invoices/{id}",
        "path_params": {"id": "in 1/x"},
        "headers": {"X-Region": "eu"},
        "params": {"expand": True},
    }
    api = make_api(placement="header", name="X-API-Key", endpoints=[ep])
    run_probe(mock_client(handler), api)
    (request,) = seen
    assert request.url.raw_path.split(b"?")[0] == b"/invoices/in%201%2Fx"
    assert request.headers["X-Region"] == "eu"
    assert request.headers["X-API-Key"] == "demo-key"
    assert request.url.params["expand"] == "true"

    missing = make_api(endpoints=[{"id": "get_invoice", "path": "/invoices/{id}"}])
    with pytest.raises(ConfigError, match="get_invoice"):
        run_probe(mock_client(handler), missing)


def test_probe_path_with_query_string_keeps_it():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"items": []})

    ep = {"id": "search", "path": "/search?type=open&tag=a&tag=b", "params": {"limit": 2}}
    run_probe(mock_client(handler), make_api(endpoints=[ep]))
    (request,) = seen
    assert request.url.path == "/search"
    assert request.url.params.multi_items() == [
        ("type", "open"),
        ("tag", "a"),
        ("tag", "b"),
        ("limit", "2"),
        ("api_key", "demo-key"),
    ]


def test_probe_head_request():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "HEAD"
        return httpx.Response(200, headers={"Content-Type": "application/json"})

    api = make_api(endpoints=[{"id": "peek", "method": "HEAD", "path": "/x"}])
    result = run_probe(mock_client(handler), api)
    assert result.contract.status == 200 and result.contract.error is None
    assert result.contract.shape == EMPTY_SHAPE
    assert result.contract.sample_count == 1
    assert result.contract.pagination == PaginationInfo(style="none")


# --------------------------------------------------------------------------- secrets (S1)


def test_probe_never_leaks_secret(provider, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("PAYFLOW_API_KEY", SECRET)
    api = make_api(secret=SECRET)  # query first (rejected by v3), then the Bearer header

    result = run_probe(provider("v3"), api)
    assert result.contract.status == 200 and result.contract.auth == BEARER_AUTH

    # httpx logs every request URL (query string included) at INFO: it must arrive redacted.
    assert "HTTP Request" in caplog.text
    assert "api_key=***" in caplog.text
    assert_no_secret(
        repr(result),
        str(result),
        result.contract.model_dump_json(),
        json.dumps(result.auth_attempts),
        caplog.text,
    )
    # The redaction filter is removed afterwards.
    assert not logging.getLogger("httpx").filters


# --------------------------------------------------------------------------- webhooks


def test_snapshot_webhook_from_samples(tmp_path):
    first = tmp_path / "paid_1.json"
    second = tmp_path / "paid_2.json"
    first.write_text(
        json.dumps({"type": "invoice.paid", "data": {"id": "in_1", "amount": 1200, "note": "x"}}),
        encoding="utf-8",
    )
    second.write_text(
        json.dumps({"type": "invoice.paid", "data": {"id": "in_2", "amount": 800}}),
        encoding="utf-8",
    )
    ep = EndpointConfig(id="invoice_paid", kind="webhook", samples=[first, second])
    contract = snapshot_webhook("payflow", ep, ProbeSettings())

    assert contract.sample_count == 2
    assert contract.shape.samples == 2
    assert contract.shape.paths["$.data.amount"].type_counts == {"int": 2}
    assert contract.shape.presence("$.data.note") == 0.5
    assert contract.auth == AuthObservation(placement="none")
    assert contract.pagination == PaginationInfo(style="none")
    assert contract.path is None
    assert contract.status == 200 and contract.error is None
    assert (contract.api, contract.endpoint_id) == ("payflow", "invoice_paid")

    no_examples = snapshot_webhook("payflow", ep, ProbeSettings(store_examples=False))
    assert all(not info.example_hashes for info in no_examples.shape.paths.values())


def test_snapshot_webhook_bad_sample(tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    for sample in (broken, tmp_path / "missing.json"):
        ep = EndpointConfig(id="invoice_paid", kind="webhook", samples=[sample])
        with pytest.raises(ConfigError, match="invoice_paid"):
            snapshot_webhook("payflow", ep, ProbeSettings())


# --------------------------------------------------------------------------- snapshot command


GITIGNORE_ENTRIES = ["observed/", "reports/", "usage.json", "events.jsonl"]


def _gitignore_entries(state_dir: Path) -> list[str]:
    lines = (state_dir / ".gitignore").read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line and not line.startswith("#")]


def test_snapshot_cli_writes_baseline(demo_workdir, use_provider, run_cli, monkeypatch):
    use_provider("v1")
    monkeypatch.chdir(demo_workdir)  # the default --config is ./driftpilot.yaml
    result = run_cli("snapshot")
    assert result.exit_code == 0, result.output

    state_dir = demo_workdir / ".driftpilot"
    baseline = state_dir / "baseline" / "payflow" / "list_invoices.json"
    assert baseline.is_file()
    assert _gitignore_entries(state_dir) == GITIGNORE_ENTRIES
    assert (state_dir / ".gitignore").read_bytes().count(b"\r\n") == 0

    contract = ContractStore(state_dir).load("baseline", "payflow", "list_invoices")
    assert contract.status == 200 and contract.error is None
    assert contract.sample_count == 3 and contract.pagination == PAGE_STYLE
    assert contract.auth == QUERY_AUTH
    assert "list_invoices" in result.output
    assert not (state_dir / "observed").exists()


def test_snapshot_refuses_overwrite(demo_workdir, use_provider, run_cli, monkeypatch):
    use_provider("v1")
    config = str(demo_workdir / "driftpilot.yaml")
    assert run_cli("snapshot", "-c", config).exit_code == 0
    baseline = demo_workdir / ".driftpilot" / "baseline" / "payflow" / "list_invoices.json"
    before = baseline.read_bytes()

    calls: list[object] = []
    patched = probe_module.make_client
    monkeypatch.setattr(probe_module, "make_client", lambda api: calls.append(api) or patched(api))

    refused = run_cli("snapshot", "-c", config)
    assert refused.exit_code == 2
    assert "--force" in refused.output
    assert calls == []  # refused before any probe
    assert baseline.read_bytes() == before

    forced = run_cli("snapshot", "--config", config, "--force")
    assert forced.exit_code == 0, forced.output
    assert len(calls) == 1
    assert ContractStore(demo_workdir / ".driftpilot").load("baseline", "payflow", "list_invoices")


def test_snapshot_exit_1_when_an_endpoint_fails(demo_workdir, use_provider, run_cli):
    use_provider("v1")
    config = demo_workdir / "driftpilot.yaml"
    text = config.read_text(encoding="utf-8")
    text = text.replace("${PAYFLOW_API_KEY:-demo-key}", "wrong-key-123")
    config.write_text(text, encoding="utf-8")

    result = run_cli("snapshot", "-c", str(config))
    assert result.exit_code == 1, result.output
    assert "auth_failed" in result.output
    state_dir = demo_workdir / ".driftpilot"
    # A failed probe is reported, not saved as a baseline.
    assert not (state_dir / "baseline" / "payflow" / "list_invoices.json").exists()
    assert (state_dir / ".gitignore").is_file()
    assert "wrong-key-123" not in result.output


def test_snapshot_cli_webhook_and_skipped(write_config, tmp_path, use_provider, run_cli):
    use_provider("v1")
    (tmp_path / "paid.json").write_text('{"data": {"amount": 5}}', encoding="utf-8")
    text = DEMO_CONFIG_YAML.replace(
        "        params: {page: 1, limit: 2}\n",
        "        params: {page: 1, limit: 2}\n"
        "      - {id: create_invoice, method: POST, path: /invoices}\n"
        "      - {id: invoice_paid, kind: webhook, samples: [paid.json]}\n",
    )
    config = str(write_config(text))
    result = run_cli("snapshot", "-c", config)
    assert result.exit_code == 0, result.output
    store = ContractStore(tmp_path / ".driftpilot")
    assert [(c.endpoint_id, c.sample_count) for c in store.all("baseline")] == [
        ("invoice_paid", 1),
        ("list_invoices", 3),
    ]
    assert "create_invoice" in result.output  # reported as skipped

    # --endpoint narrows the run; unknown names are a config error.
    only = run_cli("snapshot", "-c", config, "--endpoint", "invoice_paid", "--force")
    assert only.exit_code == 0, only.output
    unknown = run_cli("snapshot", "-c", config, "--api", "payflow", "--endpoint", "nope")
    assert unknown.exit_code == 2
    assert "nope" in unknown.output


def test_snapshot_notes_moved_auth(demo_workdir, use_provider, run_cli):
    use_provider("v3")
    result = run_cli("snapshot", "-c", str(demo_workdir / "driftpilot.yaml"))
    assert result.exit_code == 0, result.output
    # The configured query auth was rejected; the note says what worked instead.
    assert "rejected" in result.output and "Authorization" in result.output
    store = ContractStore(demo_workdir / ".driftpilot")
    contract = store.load("baseline", "payflow", "list_invoices")
    assert contract.auth == BEARER_AUTH


def test_snapshot_keeps_existing_gitignore(demo_workdir, use_provider, run_cli):
    use_provider("v1")
    state_dir = demo_workdir / ".driftpilot"
    state_dir.mkdir()
    (state_dir / ".gitignore").write_text("custom\n", encoding="utf-8")
    assert run_cli("snapshot", "-c", str(demo_workdir / "driftpilot.yaml")).exit_code == 0
    assert (state_dir / ".gitignore").read_text(encoding="utf-8") == "custom\n"


def test_snapshot_config_error_exit_2(write_config, run_cli):
    result = run_cli("snapshot", "-c", str(write_config("version: 1\napis: [broken\n")))
    assert result.exit_code == 2
    assert "YAML" in result.output
    assert "Traceback" not in result.output
    missing = run_cli("snapshot", "-c", "does/not/exist.yaml")
    assert missing.exit_code == 2 and "not found" in missing.output
