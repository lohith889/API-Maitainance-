"""Phase 4: the usage scanner, part A (CLAUDE.md section 4.8, rules A-D and F-I)."""

from __future__ import annotations

import hashlib
import textwrap
from pathlib import Path

import pytest
from conftest import DEMO_DIR

from driftpilot.config import load_config
from driftpilot.usage import (
    AuthSite,
    CallSite,
    EndpointRef,
    FieldRead,
    PaginationSite,
    Span,
    UsageIndex,
    endpoint_refs,
    scan,
    scan_source,
)

LIST = EndpointRef("payflow", "list_invoices", "GET", "/invoices")
GET_ONE = EndpointRef("payflow", "get_invoice", "GET", "/invoices/{id}")
EXPORT = EndpointRef("payflow", "export_invoices", "GET", "/invoices/export")
CREATE = EndpointRef("payflow", "create_invoice", "POST", "/invoices")
ENDPOINTS = [LIST, GET_ONE, EXPORT, CREATE]
AUTH_KEYS = {"payflow": {"api_key", "Authorization", "X-API-Key", "access_token"}}

FILE = Path("mod.py")


def scan_text(
    source: str | bytes,
    endpoints: list[EndpointRef] | None = None,
    auth_keys: dict[str, set[str]] | None = None,
    first_party: set[str] | None = None,
) -> UsageIndex:
    data = source if isinstance(source, bytes) else textwrap.dedent(source).encode("utf-8")
    return scan_source(
        data,
        FILE,
        endpoints if endpoints is not None else ENDPOINTS,
        auth_keys if auth_keys is not None else AUTH_KEYS,
        first_party_modules=first_party if first_party is not None else set(),
    )


def text_of(source: bytes, span: Span) -> bytes:
    return source[span.start : span.end]


def reads_at(index: UsageIndex, path: str | None, **where) -> list[FieldRead]:
    found = [r for r in index.reads if r.path == path]
    for attr, value in where.items():
        found = [r for r in found if getattr(r, attr) == value]
    return found


def paths(index: UsageIndex) -> set[str | None]:
    return {r.path for r in index.reads}


# --------------------------------------------------------------------------- rule A: call sites


def test_call_site_literal_url():
    index = scan_text(
        """\
        def load(client):
            return client.get("/invoices")
        """
    )
    assert len(index.call_sites) == 1
    site = index.call_sites[0]
    assert isinstance(site, CallSite)
    assert (site.api, site.endpoint_id, site.method) == ("payflow", "list_invoices", "GET")
    assert site.line == 2 and site.function == "load"
    assert index.used_endpoints() == {("payflow", "list_invoices")}


def test_call_site_span_covers_the_call():
    source = b'def load(client):\n    return client.get("/invoices")\n'
    (site,) = scan_text(source).call_sites
    assert text_of(source, site.span) == b'client.get("/invoices")'


@pytest.mark.parametrize(
    "snippet",
    [
        'BASE = "https://x.test"\nclient.get(f"{BASE}/invoices")',
        'BASE = "https://x.test"\nclient.get(BASE + "/invoices")',
        'client.get(f"{unknown_base}/invoices")',
        'client.get(base + "/invoices")',
        'URL = "/invoices"\nclient.get(URL)',
        'requests.get("https://x.test/invoices")',
        'httpx.get("https://x.test/invoices")',
        'client.request("GET", "/invoices")',
        'URL = "/invoices"\nclient.request("GET", url=URL)',
        'client.request(method="GET", url="/invoices")',
        'self.session.get("/invoices")',
        'client.get(url="/invoices")',
        'client.get("/invoices?status=open")',
        'client.get(f"/invoices?status={status}")',
        'client.get("/v2/invoices")',
        'client.get("/invoices/")',
        "async def f(client):\n    await client.get('/invoices')",
        "async def f(client):\n    resp = await client.get('/invoices')\n    return resp",
    ],
)
def test_call_site_url_variants(snippet):
    index = scan_text(snippet + "\n", endpoints=[LIST])
    assert [(s.endpoint_id, s.method) for s in index.call_sites] == [("list_invoices", "GET")]


@pytest.mark.parametrize(
    "snippet",
    [
        'client.get("/customers")',
        'client.get("/my-invoices")',
        'client.get("/invoices/42/lines")',
        "client.get(url)",
        'client.get(some_function("/invoices"))',
        "client.get()",
        'client.request(method, "/invoices")',
    ],
)
def test_call_site_non_matches(snippet):
    assert scan_text(snippet + "\n", endpoints=[LIST]).call_sites == []


def test_path_template_param():
    index = scan_text(
        """\
        def one(client, inv_id):
            a = client.get(f"/invoices/{inv_id}")
            b = client.get("/invoices/" + str(inv_id))
            c = client.get("/invoices/in_42")
            return a, b, c
        """,
        endpoints=[GET_ONE],
    )
    assert [s.endpoint_id for s in index.call_sites] == ["get_invoice"] * 3


def test_longest_literal_template_wins():
    index = scan_text(
        """\
        def f(client, inv_id):
            client.get("/invoices/export")
            client.get(f"/invoices/{inv_id}")
            client.get("/invoices")
        """
    )
    assert [(s.line, s.endpoint_id) for s in index.call_sites] == [
        (2, "export_invoices"),
        (3, "get_invoice"),
        (4, "list_invoices"),
    ]


def test_method_must_match():
    index = scan_text('client.post("/invoices")\nclient.get("/invoices")\n')
    assert [(s.endpoint_id, s.method) for s in index.call_sites] == [
        ("create_invoice", "POST"),
        ("list_invoices", "GET"),
    ]
    only_get = scan_text('client.post("/invoices")\n', endpoints=[LIST])
    assert only_get.call_sites == []


def test_non_matching_get_ignored():
    index = scan_text(
        """\
        import os
        totals = {}
        x = totals.get("x", 0)
        key = os.environ.get("A")
        y = totals.get(key)
        """
    )
    assert index.call_sites == [] and index.reads == []


def test_call_site_at_module_level_has_no_function():
    (site,) = scan_text('client.get("/invoices")\n').call_sites
    assert site.function is None


# --------------------------------------------------------------------------- rules B and C: reads


def test_json_root_and_subscript():
    index = scan_text(
        """\
        def f(client):
            r = client.get("/invoices")
            r.raise_for_status()
            body = r.json()
            return body["data"]
        """
    )
    (read,) = reads_at(index, "$.data")
    assert (read.access, read.api, read.endpoint_id) == ("subscript", "payflow", "list_invoices")
    assert read.line == 5


def test_json_chained_calls():
    index = scan_text(
        """\
        def f(client):
            a = client.get("/invoices").json()["data"]
            b = client.get("/invoices").raise_for_status().json()["more"]
            return a, b
        """
    )
    assert {"$.data", "$.more"} <= paths(index)


async_snippet = """\
async def f(client):
    resp = await client.get("/invoices")
    body = resp.json()
    return body["data"]
"""


def test_json_root_await():
    assert "$.data" in paths(scan_text(async_snippet))


def test_get_access():
    source = (
        b'def f(c):\n    b = c.get("/invoices").json()\n    x = b.get("k")\n    y = b.get("k", 0)\n'
    )
    index = scan_text(source)
    k_reads = reads_at(index, "$.k")
    assert len(k_reads) == 2
    assert all(r.access == "get" for r in k_reads)
    assert [text_of(source, r.key_span) for r in k_reads] == [b'"k"', b'"k"']
    assert [text_of(source, r.expr_span) for r in k_reads] == [b'b.get("k")', b'b.get("k", 0)']


def test_loop_and_comprehension_elements():
    index = scan_text(
        """\
        def f(client):
            body = client.get("/invoices").json()
            for inv in body["data"]:
                print(inv["amount"])
            return [i["number"] for i in body["data"]]
        """
    )
    assert {"$.data", "$.data[].amount", "$.data[].number"} <= paths(index)
    assert None not in paths(index)


def test_index_access():
    source = b'def f(c):\n    body = c.get("/invoices").json()\n    return body["data"][0]["id"]\n'
    index = scan_text(source)
    assert paths(index) == {"$.data", "$.data[]", "$.data[].id"}
    assert {r.access for r in index.reads} == {"subscript"}
    (item,) = reads_at(index, "$.data[]")
    assert item.key_span is None
    assert text_of(source, item.expr_span) == b'body["data"][0]'
    (idn,) = reads_at(index, "$.data[].id")
    assert text_of(source, idn.key_span) == b'"id"'
    assert text_of(source, idn.expr_span) == b'body["data"][0]["id"]'


def test_negative_index_is_an_element_read():
    index = scan_text('b = c.get("/invoices").json()\nx = b["data"][-1]["id"]\n')
    assert paths(index) == {"$.data", "$.data[]", "$.data[].id"}


def test_alias_and_name_uses():
    source = (
        b"def f(c):\n"
        b'    body = c.get("/invoices").json()\n'
        b'    for inv in body["data"]:\n'
        b'        n = inv["number"]\n'
        b'        s = "INV-" + n\n'
        b"        return s\n"
    )
    index = scan_text(source)
    binding, use = sorted(reads_at(index, "$.data[].number"), key=lambda r: r.line)
    assert (binding.access, binding.context, binding.line) == ("subscript", "stored", 4)
    assert text_of(source, binding.key_span) == b'"number"'
    assert (use.access, use.context, use.line) == ("none", "concat_str", 5)
    assert use.key_span is None
    assert text_of(source, use.expr_span) == b"n"
    # `return s` uses a name that is not tracked: s is a str built from a read, not a read.
    assert len(reads_at(index, "$.data[].number")) == 2


def test_name_use_skipped_when_subscripted_or_method_receiver():
    index = scan_text(
        """\
        def f(c):
            body = c.get("/invoices").json()
            a = body["data"]
            b = body.get("x")
            d = body.keys()
            return a, b, d
        """
    )
    # `body` itself yields no name-use read: each use was subscripted, .get-ed or a receiver.
    assert not [r for r in index.reads if r.path == "$" and r.access == "none"]


def test_root_name_use_is_a_read():
    index = scan_text(
        """\
        def f(c):
            body = c.get("/invoices").json()
            print(body)
        """
    )
    (read,) = reads_at(index, "$")
    assert (read.access, read.context) == ("none", "passed")


def test_binding_from_several_tracked_values_reads_each():
    index = scan_text(
        """\
        def f(c, flag):
            if flag:
                v = c.get("/invoices").json()
            else:
                v = c.get("/invoices/7").json()
            return v["x"]
        """
    )
    assert {r.endpoint_id for r in reads_at(index, "$.x")} == {"list_invoices", "get_invoice"}


def test_walrus_and_ternary_bindings():
    index = scan_text(
        """\
        def f(c, flag):
            if (body := c.get("/invoices").json()):
                x = body["a"]
            y = (c.get("/invoices").json() if flag else {})["b"]
            z = (c.get("/invoices").json().get("c") or [])[0]
            return x, y, z
        """
    )
    assert {"$.a", "$.b", "$.c", "$.c[]"} <= paths(index)


def test_module_and_closure_scopes():
    index = scan_text(
        """\
        DATA = requests.get("/invoices").json()

        def read():
            return DATA["data"]

        def outer(c):
            body = c.get("/invoices").json()

            def inner():
                return body["inner"]

            return inner
        """
    )
    assert {"$.data", "$.inner"} <= paths(index)


def test_local_name_shadows_enclosing_scope():
    index = scan_text(
        """\
        body = requests.get("/invoices").json()

        def f():
            body = {"data": 1}
            return body["data"]
        """
    )
    assert reads_at(index, "$.data") == []


def test_dynamic_key_unresolved():
    index = scan_text(
        """\
        def f(c, k):
            inv = c.get("/invoices").json()
            a = inv[k]
            b = inv.get(k)
            c2 = inv[1:]
            d = inv[f"x{k}"]
            return a, b, c2, d
        """
    )
    unresolved = [r for r in index.reads if r.path is None]
    assert len(unresolved) == 4
    assert {r.reason for r in unresolved} == {"dynamic_key"}
    assert {r.access for r in unresolved} == {"subscript", "get"}
    assert all(r.key_span is None for r in unresolved)


def test_unsupported_constructs_are_unresolved():
    index = scan_text(
        """\
        class Holder:
            def load(self, c):
                self.data = c.get("/invoices").json()

        def g(c, store):
            body = c.get("/invoices").json()
            store["x"] = body
            a, b = body
            for k, v in body["data"]:
                pass
            for k, v in body.items():
                pass
            n = sum(1 for _ in body.values())
            return a, b, n

        def h(c):
            global SAVED
            SAVED = c.get("/invoices").json()
        """
    )
    unresolved = [r for r in index.reads if r.path is None]
    assert {r.reason for r in unresolved} == {"unsupported_construct"}
    assert sorted(r.line for r in unresolved) == [3, 7, 8, 9, 11, 13, 18]


def test_storing_a_response_is_unresolved_too():
    index = scan_text(
        """\
        class C:
            def load(self, client):
                self.resp = client.get("/invoices")
        """
    )
    (read,) = [r for r in index.reads if r.path is None]
    assert read.reason == "unsupported_construct"


def test_function_span_is_the_enclosing_def():
    source = (
        b"X = 1\n\n"
        b"def fetch(c):\n"
        b'    body = c.get("/invoices").json()\n'
        b'    return body["data"]\n\n'
        b"def other():\n    pass\n"
    )
    (read,) = reads_at(scan_text(source), "$.data")
    text = text_of(source, read.function_span)
    assert text.startswith(b"def fetch(c):") and text.endswith(b'return body["data"]')


def test_function_span_none_at_module_level():
    (read,) = reads_at(scan_text('b = c.get("/invoices").json()\nx = b["a"]\n'), "$.a")
    assert read.function_span is None


# --------------------------------------------------------------------------- rule F: contexts

WRAP = "def f(client, other, lst, d, t):\n    body = client.get('/invoices').json()\n"

CONTEXT_CASES = [
    ("other", 'y = body["a"].upper()'),
    ("other", 'y = body["a"]["b"]'),
    ("other", 'y = body["a"].get("b")'),
    ("other", 'y = body["a"]()'),
    ("concat_str", 'y = "INV-" + body["a"]'),
    ("concat_str", 'y = body["a"] + "-x"'),
    ("concat_str", 'y = body["a"] + f"{other}"'),
    ("arithmetic", 'y = body["a"] + 1'),
    ("arithmetic", 'y = 1.5 + body["a"]'),
    ("arithmetic", 'y = body["a"] - other'),
    ("arithmetic", 'y = body["a"] * 2'),
    ("arithmetic", 'y = 10 / body["a"]'),
    ("arithmetic", 'y = body["a"] // 2'),
    ("arithmetic", 'y = body["a"] % 3'),
    ("arithmetic", 'y = body["a"] ** 2'),
    ("arithmetic", 't -= body["a"]'),
    ("arithmetic", 't *= body["a"]'),
    ("add_unknown", 'y = body["a"] + other'),
    ("add_unknown", 'y = other + body["a"]'),
    ("add_unknown", 't += body["a"]'),
    ("format", "y = f\"{body['a']}\""),
    ("format", "y = f\"{body['a']:>8}\""),
    ("format", 'y = str(body["a"])'),
    ("format", 'y = "%s" % body["a"]'),
    ("format", 'y = "%s-%s" % (body["a"], other)'),
    ("format", 'y = "{}".format(body["a"])'),
    ("format", 'y = "{x}".format(x=body["a"])'),
    ("numeric_cast", 'y = int(body["a"])'),
    ("numeric_cast", 'y = float(body["a"])'),
    ("numeric_cast", 'y = Decimal(body["a"])'),
    ("numeric_cast", 'y = round(body["a"], 2)'),
    ("compare", 'y = body["a"] == "paid"'),
    ("compare", 'y = 3 < body["a"]'),
    ("compare", 'y = body["a"] in other'),
    ("iterate", 'for x in body["a"]:\n    pass'),
    ("iterate", 'y = [x for x in body["a"]]'),
    ("iterate", 'lst.extend(body["a"])'),
    ("bool_test", 'if body["a"]:\n    pass'),
    ("bool_test", 'while body["a"]:\n    break'),
    ("bool_test", 'y = not body["a"]'),
    ("bool_test", 'y = body["a"] and other'),
    ("bool_test", 'y = body["a"] or other'),
    ("bool_test", 'y = 1 if body["a"] else 2'),
    ("passed", 'print(body["a"])'),
    ("passed", 'other(k=body["a"])'),
    ("passed", 'other(*body["a"])'),
    ("passed", 'd.get(body["a"], 0)'),
    ("stored", 'y = body["a"]'),
    ("stored", 'y: int = body["a"]'),
    ("stored", 'y = [body["a"], 1]'),
    ("stored", 'y = {"k": body["a"]}'),
    ("stored", 'y = (body["a"], 1)'),
    ("stored", 'y = {body["a"]}'),
    ("stored", 'd[body["a"]] = 1'),
    ("stored", 'return body["a"]'),
    ("other", 'assert body["a"]'),
    ("other", 'body["a"]'),
]


@pytest.mark.parametrize(("expected", "line"), CONTEXT_CASES)
def test_contexts(expected, line):
    body = "".join(f"    {part}\n" for part in line.split("\n"))
    index = scan_text(WRAP + body)
    found = [r for r in index.reads if r.path == "$.a" and r.access == "subscript"]
    assert [r.context for r in found] == [expected], line


def test_name_use_contexts_follow_the_same_rules():
    index = scan_text(
        """\
        def f(c, other):
            body = c.get("/invoices").json()
            a = body["a"]
            if a:
                pass
            b = a == 3
            return int(a), "x" + a, a + other
        """
    )
    uses = sorted(
        (r for r in reads_at(index, "$.a") if r.access == "none"), key=lambda r: (r.line, r.col)
    )
    assert [r.context for r in uses] == [
        "bool_test",
        "compare",
        "numeric_cast",
        "concat_str",
        "add_unknown",
    ]


# --------------------------------------------------------------------------- spans


def test_key_span_bytes_exact():
    source = (
        b"def f(c):\r\n"
        b'    body = c.get("/invoices").json()\r\n'
        b'    for inv in body["data"]:\r\n'
        b'        x = "caf\xc3\xa9"; y = inv["amount"]; z = inv[\'number\']\r\n'
    )
    index = scan_text(source)
    (amount,) = reads_at(index, "$.data[].amount")
    assert text_of(source, amount.key_span) == b'"amount"'
    assert text_of(source, amount.expr_span) == b'inv["amount"]'
    (number,) = reads_at(index, "$.data[].number")
    assert text_of(source, number.key_span) == b"'number'"
    assert text_of(source, number.expr_span) == b"inv['number']"


def test_expr_span_bytes_exact():
    source = (
        b"def f(c):\n"
        b'    for inv in c.get("/invoices").json()["data"]:\n'
        b'        "INV-" + inv["number"]\n'
    )
    (read,) = reads_at(scan_text(source), "$.data[].number")
    assert text_of(source, read.expr_span) == b'inv["number"]'


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
def test_spans_with_every_newline_style(newline):
    lines = [
        b"# \xc3\xa9\xc3\xa8 comment",
        b"def f(c):",
        b'    inv = c.get("/invoices").json()',
        b'    s = "\xe2\x82\xac"; return inv["amount"]',
    ]
    source = newline.join(lines) + newline
    (read,) = reads_at(scan_text(source), "$.amount")
    assert text_of(source, read.key_span) == b'"amount"'
    assert text_of(source, read.expr_span) == b'inv["amount"]'
    assert read.line == 4


def test_spans_with_utf8_bom():
    source = b'\xef\xbb\xbfdef f(c):\n    inv = c.get("/invoices").json()\n    return inv["a"]\n'
    index = scan_text(source)
    (read,) = reads_at(index, "$.a")
    assert text_of(source, read.expr_span) == b'inv["a"]'
    (site,) = index.call_sites
    assert text_of(source, site.span) == b'c.get("/invoices")'


def test_non_utf8_source_is_skipped_with_a_warning():
    source = b'# -*- coding: latin-1 -*-\nx = "\xe9"\nr = c.get("/invoices")\n'
    index = scan_text(source)
    assert index.call_sites == [] and index.file_hashes == {}
    assert len(index.warnings) == 1 and "mod.py" in index.warnings[0]


# --------------------------------------------------------------------------- rule G: auth sites


def test_auth_site_params_literal():
    source = (
        b'def f(c, page):\n    return c.get("/invoices", params={"api_key": KEY, "page": page})\n'
    )
    (site,) = scan_text(source).auth_sites
    assert isinstance(site, AuthSite)
    assert (site.api, site.kwarg, site.key, site.literal, site.line) == (
        "payflow",
        "params",
        "api_key",
        True,
        2,
    )
    assert text_of(source, site.call_span).startswith(b'c.get("/invoices"')


def test_auth_site_header_names_are_case_insensitive():
    index = scan_text(
        """\
        def f(c):
            a = c.get("/invoices", headers={"authorization": "Bearer x"})
            b = c.get("/invoices", headers={"X-Api-Key": "x"})
            return a, b
        """
    )
    assert sorted((s.kwarg, s.key) for s in index.auth_sites) == [
        ("headers", "X-Api-Key"),
        ("headers", "authorization"),
    ]
    assert all(s.literal for s in index.auth_sites)


def test_auth_site_params_names_are_case_sensitive():
    index = scan_text('c.get("/invoices", params={"API_KEY": 1})\n')
    assert index.auth_sites == []


def test_auth_site_ignores_unrelated_keys():
    index = scan_text('c.get("/invoices", params={"page": 1}, headers={"Accept": "x"})\n')
    assert index.auth_sites == []


def test_auth_site_non_literal_dict_on_call_site():
    index = scan_text(
        """\
        def f(c, p, h):
            c.get("/invoices", params=p)
            c.get("/invoices", headers=h)
            c.get("/invoices", params={**p, "x": 1})
        """
    )
    assert [(s.kwarg, s.key, s.literal) for s in index.auth_sites] == [
        ("params", "", False),
        ("headers", "", False),
        ("params", "", False),
    ]


def test_auth_site_client_constructor():
    index = scan_text(
        """\
        import httpx
        client = httpx.Client(base_url="https://x.test", params={"api_key": KEY})
        aclient = httpx.AsyncClient(headers={"Authorization": "Bearer " + KEY})
        other = httpx.Client(params=p)
        """
    )
    assert sorted((s.line, s.kwarg, s.key, s.literal) for s in index.auth_sites) == [
        (2, "params", "api_key", True),
        (3, "headers", "Authorization", True),
    ]
    assert index.call_sites == []


def test_auth_site_constructor_goes_to_every_api_with_that_key():
    auth_keys = {"a": {"api_key"}, "b": {"api_key", "X-Key"}, "c": {"X-Key"}}
    index = scan_text('import httpx\nhttpx.Client(params={"api_key": K})\n', auth_keys=auth_keys)
    assert sorted(s.api for s in index.auth_sites) == ["a", "b"]


def test_auth_site_on_call_uses_that_calls_api_only():
    endpoints = [LIST, EndpointRef("other", "ping", "GET", "/ping")]
    auth_keys = {"payflow": {"api_key"}, "other": {"token"}}
    index = scan_text(
        'c.get("/invoices", params={"token": 1})\nc.get("/ping", params={"token": 1})\n',
        endpoints=endpoints,
        auth_keys=auth_keys,
    )
    assert [(s.api, s.key) for s in index.auth_sites] == [("other", "token")]


# --------------------------------------------------------------------------- rule H: pagination


def test_pagination_site():
    index = scan_text(
        """\
        def fetch(client):
            page = 1
            while True:
                body = client.get("/invoices", params={"page": page}).json()
                if not body["has_more"]:
                    break
                page += 1
        """
    )
    (site,) = index.pagination_sites
    assert isinstance(site, PaginationSite)
    assert (site.api, site.endpoint_id, site.line) == ("payflow", "list_invoices", 3)
    assert (site.request_param, site.response_field) == ("page", "$.has_more")


def test_pagination_site_loop_span():
    source = (
        b"def fetch(c):\n"
        b"    for p in range(3):\n"
        b'        c.get("/invoices", params={"cursor": p})\n'
        b"    return 1\n"
    )
    (site,) = scan_text(source).pagination_sites
    assert text_of(source, site.loop_span).startswith(b"for p in range(3):")
    assert text_of(source, site.loop_span).endswith(b'{"cursor": p})')
    assert (site.request_param, site.response_field) == ("cursor", None)


def test_pagination_site_from_response_field_only():
    index = scan_text(
        """\
        def fetch(client):
            cursor = None
            while True:
                body = client.get("/invoices").json()
                cursor = body["next_cursor"]
                if cursor is None:
                    break
        """
    )
    (site,) = index.pagination_sites
    assert (site.request_param, site.response_field) == (None, "$.next_cursor")


def test_pagination_site_while_test_counts():
    index = scan_text(
        """\
        def fetch(client):
            body = client.get("/invoices").json()
            while body["has_more"]:
                body = client.get("/invoices").json()
        """
    )
    (site,) = index.pagination_sites
    assert site.response_field == "$.has_more"


@pytest.mark.parametrize(
    "snippet",
    [
        # no pagination evidence
        'for i in ids:\n    client.get("/invoices", params={"status": i})\n',
        # the call is the loop's iterable: it runs once
        'for inv in client.get("/invoices", params={"page": 1}).json()["data"]:\n    pass\n',
        # a response field below the top level is not pagination
        'while go:\n    b = client.get("/invoices").json()\n    x = b["data"]["page"]\n',
        # no loop at all
        'client.get("/invoices", params={"page": 1})\n',
        # another endpoint's response field
        'cfg = client.get("/invoices/7").json()\nwhile go:\n    client.get("/invoices")\n'
        '    x = cfg["has_more"]\n',
    ],
)
def test_no_pagination_site(snippet):
    assert scan_text(snippet).pagination_sites == []


def test_pagination_site_is_the_innermost_loop_with_evidence():
    index = scan_text(
        """\
        def fetch(client, apis):
            for api in apis:
                page = 1
                while True:
                    client.get("/invoices", params={"page": page})
        """
    )
    (site,) = index.pagination_sites
    assert site.line == 4


# --------------------------------------------------------------------------- rule I and scan()

CONFIG = """\
version: 1
apis:
  payflow:
    base_url: http://x.test
    auth: {value: k, placement: query, name: api_key}
    endpoints:
      - {id: list_invoices, path: /invoices}
      - {id: get_invoice, path: "/invoices/{id}"}
      - {id: hook, kind: webhook, samples: [s.json]}
code:
  paths: [src]
  exclude: ["src/skip_*.py", "src/gen/**"]
"""
GOOD = 'def f(c):\n    return c.get("/invoices").json()["data"]\n'


@pytest.fixture
def project(tmp_path, write_config):
    (tmp_path / "s.json").write_text("{}", encoding="utf-8")
    src = tmp_path / "src"
    src.mkdir()
    for name in ("a.py", "skip_me.py"):
        (src / name).write_text(GOOD, encoding="utf-8")
    return tmp_path, write_config(CONFIG)


def test_endpoint_refs(project):
    _, config = project
    refs = endpoint_refs(load_config(config))
    assert refs == [
        EndpointRef("payflow", "list_invoices", "GET", "/invoices"),
        EndpointRef("payflow", "get_invoice", "GET", "/invoices/{id}"),
    ]


def test_syntax_error_file_warned(project):
    root, config = project
    (root / "src" / "broken.py").write_bytes(b"def f(:\n    pass\n")
    index = scan(load_config(config))
    assert len(index.warnings) == 1 and "broken.py" in index.warnings[0]
    assert {p.name for p in index.file_hashes} == {"a.py"}
    assert any(r.file.name == "a.py" for r in index.reads)  # the other files are still scanned


def test_exclude_globs(project):
    root, config = project
    (root / "src" / "gen").mkdir()
    (root / "src" / "gen" / "deep.py").write_text(GOOD, encoding="utf-8")
    index = scan(load_config(config))
    assert {p.name for p in index.file_hashes} == {"a.py"}


def test_no_excludes_scans_everything(project, write_config):
    root, _ = project
    config = write_config(CONFIG.replace('exclude: ["src/skip_*.py", "src/gen/**"]', "exclude: []"))
    index = scan(load_config(config))
    assert {p.name for p in index.file_hashes} == {"a.py", "skip_me.py"}


def test_file_hashes_recorded(project):
    root, config = project
    index = scan(load_config(config))
    target = (root / "src" / "a.py").resolve()
    assert index.file_hashes[target] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert all(path.is_absolute() for path in index.file_hashes)


def test_scan_skips_virtualenvs_and_caches(project):
    root, config = project
    venv = root / "src" / "env" / "lib"
    venv.mkdir(parents=True)
    (root / "src" / "env" / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    (venv / "dep.py").write_text(GOOD, encoding="utf-8")
    cache = root / "src" / "__pycache__"
    cache.mkdir()
    (cache / "junk.py").write_text(GOOD, encoding="utf-8")
    index = scan(load_config(config))
    assert {p.name for p in index.file_hashes} == {"a.py"}


def test_scan_accepts_a_file_path_and_reports_missing_paths(tmp_path, write_config):
    (tmp_path / "one.py").write_text(GOOD, encoding="utf-8")
    config = write_config(CONFIG.replace("paths: [src]", "paths: [one.py, missing]"))
    index = scan(load_config(config))
    assert {p.name for p in index.file_hashes} == {"one.py"}
    assert any("missing" in w for w in index.warnings)


def test_scan_results_are_sorted_and_deterministic(project):
    root, config = project
    (root / "src" / "b.py").write_text(GOOD, encoding="utf-8")
    cfg = load_config(config)
    first, second = scan(cfg), scan(cfg)
    assert first == second
    files = [r.file for r in first.reads]
    assert files == sorted(files)


def test_index_helpers():
    index = scan_text(
        """\
        def f(c):
            b = c.get("/invoices").json()
            c.get("/invoices/export")
            return b["a"]
        """
    )
    assert index.used_endpoints() == {("payflow", "list_invoices"), ("payflow", "export_invoices")}
    assert [r.path for r in index.reads_for("payflow", "list_invoices")] == ["$.a"]
    assert index.reads_for("payflow", "export_invoices") == []
    assert index.reads_for("payflow", "nothing") == []


def test_scan_never_executes_code(tmp_path):
    marker = tmp_path / "ran.txt"
    source = f'open({str(marker)!r}, "w").write("x")\nc.get("/invoices")\n'
    index = scan_text(source)
    assert not marker.exists()
    assert len(index.call_sites) == 1


def test_source_with_deep_nesting_does_not_crash():
    source = "x = " + "(" * 400 + "1" + ")" * 400 + "\n" + 'c.get("/invoices")\n'
    index = scan_text(source)
    assert isinstance(index, UsageIndex)  # scanned, or skipped with a warning; never a crash


# --------------------------------------------------------------------------- the demo files


def test_demo_consumer_fetch_invoices(clean_env):  # the part Phase 4 can see
    index = scan(load_config(DEMO_DIR / "driftpilot.yaml"))
    billing = (DEMO_DIR / "consumer" / "billing.py").resolve()
    assert set(index.file_hashes) == {billing}  # test_billing.py is excluded
    (site,) = index.call_sites
    assert (site.file, site.line, site.endpoint_id, site.method) == (
        billing,
        18,
        "list_invoices",
        "GET",
    )
    (auth,) = index.auth_sites
    assert (auth.line, auth.kwarg, auth.key, auth.literal) == (18, "params", "api_key", True)
    (pagination,) = index.pagination_sites
    assert (pagination.request_param, pagination.response_field) == ("page", "$.has_more")
    by_line = {(r.line, r.path, r.access, r.context) for r in index.reads}
    assert (21, "$.data", "subscript", "iterate") in by_line
    assert (22, "$.has_more", "subscript", "bool_test") in by_line
    assert all(r.path is not None for r in index.reads)


# =========================================================================== Phase 5: rule E
# Interprocedural flow within one module, extend/+=/append bindings, first-party calls.


def unresolved(index: UsageIndex) -> list[FieldRead]:
    return [r for r in index.reads if r.path is None]


def test_return_propagation():
    index = scan_text(
        """\
        def fetch(c):
            return c.get("/invoices").json()["data"]

        def main(c):
            items = fetch(c)
            for i in items:
                print(i["amount"])
        """
    )
    assert "$.data[].amount" in paths(index)
    assert unresolved(index) == []


def test_return_propagation_through_names_and_responses():
    index = scan_text(
        """\
        def get_resp(c):
            return c.get("/invoices")

        def get_body(c):
            body = get_resp(c).json()
            return body

        def main(c):
            return get_body(c)["total"]
        """
    )
    assert "$.total" in paths(index)


def test_return_propagation_does_not_cross_a_shadowing_local():
    index = scan_text(
        """\
        def fetch(c):
            return c.get("/invoices").json()

        def main(c, fetch):
            return fetch(c)["x"]
        """
    )
    assert reads_at(index, "$.x") == []


def test_function_defined_twice_is_ambiguous_and_not_followed():
    index = scan_text(
        """\
        def fetch(c):
            return c.get("/invoices").json()

        def fetch(c):
            return {}

        def main(c):
            return fetch(c)["x"]
        """
    )
    assert reads_at(index, "$.x") == []


@pytest.mark.parametrize(
    "call",
    ["total(items)", "total(invs=items)", "total(items, 2)", "total(scale=2, invs=items)"],
)
def test_param_binding_positional_and_keyword(call):
    index = scan_text(
        f"""\
        def total(invs, scale=1):
            return sum(i["amount"] for i in invs) * scale

        def main(c):
            items = c.get("/invoices").json()["data"]
            return {call}
        """
    )
    assert "$.data[].amount" in paths(index)
    assert unresolved(index) == []


def test_param_binding_keyword_only_and_default_params():
    index = scan_text(
        """\
        def show(label, *, rows=None):
            for r in rows:
                print(label, r["id"])

        def main(c):
            show("x", rows=c.get("/invoices").json()["data"])
        """
    )
    assert "$.data[].id" in paths(index)
    assert unresolved(index) == []


def test_param_binding_ignores_star_params_and_flags_the_lost_argument():
    index = scan_text(
        """\
        def f(*args, **kwargs):
            return args[0]["x"]

        def main(c):
            body = c.get("/invoices").json()
            f(body)
            f(k=body)
        """
    )
    assert reads_at(index, "$.x") == []
    lost = unresolved(index)
    assert sorted(r.line for r in lost) == [6, 7]
    assert {r.reason for r in lost} == {"unsupported_construct"}


def test_param_binding_through_a_chain_of_calls():
    index = scan_text(
        """\
        def a(x):
            return b(x)

        def b(y):
            return c(y)

        def c(z):
            return z["deep"]

        def main(client):
            return a(client.get("/invoices").json())
        """
    )
    assert "$.deep" in paths(index)


def test_param_binding_from_a_later_defined_caller():
    index = scan_text(
        """\
        def use(items):
            return [i["id"] for i in items]

        def make(c):
            return c.get("/invoices").json()["data"]

        def main(c):
            return use(make(c))
        """
    )
    assert "$.data[].id" in paths(index)


def test_extend_and_iadd():
    index = scan_text(
        """\
        def f(c):
            body = c.get("/invoices").json()
            a = []
            a.extend(body["data"])
            for x in a:
                print(x["id"])
            b = []
            b += body["more"]
            return [y["n"] for y in b]
        """
    )
    assert {"$.data[].id", "$.more[].n"} <= paths(index)
    assert unresolved(index) == []


def test_iadd_context_depends_on_the_target_being_a_list():
    index = scan_text(
        """\
        def f(c, t):
            body = c.get("/invoices").json()
            lst = []
            lst += body["rows"]
            t += body["amount"]
        """
    )
    (rows,) = reads_at(index, "$.rows")
    (amount,) = reads_at(index, "$.amount")
    assert rows.context == "iterate"
    assert amount.context == "add_unknown"


def test_extend_in_another_scope_binds_the_enclosing_name():
    index = scan_text(
        """\
        ITEMS = []

        def load(c):
            ITEMS.extend(c.get("/invoices").json()["data"])

        def use():
            return [i["id"] for i in ITEMS]
        """
    )
    assert "$.data[].id" in paths(index)


def test_append():
    index = scan_text(
        """\
        def f(c):
            out = []
            for inv in c.get("/invoices").json()["data"]:
                out.append(inv)
            for x in out:
                print(x["id"])
            return out[0]["name"]
        """
    )
    assert {"$.data[].id", "$.data[].name"} <= paths(index)
    assert unresolved(index) == []


def test_append_of_a_field_makes_elements_that_field():
    index = scan_text(
        """\
        def f(c):
            ids = []
            for inv in c.get("/invoices").json()["data"]:
                ids.append(inv["id"])
            return ["id-" + i for i in ids]
        """
    )
    uses = [r for r in reads_at(index, "$.data[].id") if r.access == "none"]
    assert [r.context for r in uses] == ["concat_str"]


def test_append_list_flows_through_return_and_parameters():
    index = scan_text(
        """\
        def collect(c):
            out = []
            for inv in c.get("/invoices").json()["data"]:
                out.append(inv)
            return out

        def show(rows):
            for r in rows:
                print(r["name"])

        def main(c):
            show(collect(c))
        """
    )
    assert "$.data[].name" in paths(index)


def test_recursion_terminates():
    index = scan_text(
        """\
        def ping(x):
            return pong(x["a"])

        def pong(x):
            return ping(x["b"])

        def walk(node):
            for child in node["children"]:
                walk(child)
            return walk(node["next"])

        def main(c):
            body = c.get("/invoices").json()
            ping(body)
            walk(body)
        """
    )
    assert {"$.a", "$.a.b", "$.children"} <= paths(index)
    assert all(r.path is None or len(r.path) < 600 for r in index.reads)


def test_first_party_call_is_unresolved():
    index = scan_text(
        """\
        import json
        import helpers
        import helpers as h
        import pkg.sub
        import logging
        from helpers import summarize
        from pkg.mod import thing as renamed
        from . import sibling
        from .other import more

        logger = logging.getLogger(__name__)

        def f(c):
            body = c.get("/invoices").json()
            summarize(body)
            helpers.run(body["data"])
            h.run(k=body)
            pkg.sub.go(*body["rows"])
            renamed(body)
            sibling.go(body)
            more(body)
            print(body)
            json.dumps(body)
            logger.info(body)
        """,
        first_party={"helpers", "pkg"},
    )
    flagged = unresolved(index)
    assert sorted(r.line for r in flagged) == [15, 16, 17, 18, 19, 20, 21]
    assert {r.reason for r in flagged} == {"passed_out_of_module"}
    assert {r.context for r in flagged} == {"passed"}
    # the same calls also record an ordinary `passed` read, and print/json/logger only that
    passed_lines = {r.line for r in index.reads if r.context == "passed" and r.path is not None}
    assert {22, 23, 24} <= passed_lines


def test_third_party_and_stdlib_calls_are_not_unresolved():
    index = scan_text(
        """\
        import requests
        import os.path
        from decimal import Decimal

        def f(c):
            body = c.get("/invoices").json()
            requests.post("https://x.test", json=body)
            os.path.join("a", body["name"])
            Decimal(body["amount"])
        """,
        first_party={"helpers"},
    )
    assert unresolved(index) == []


def test_first_party_name_shadowed_by_a_local_is_not_unresolved():
    index = scan_text(
        """\
        from helpers import summarize

        def f(c, summarize):
            summarize(c.get("/invoices").json())
        """,
        first_party={"helpers"},
    )
    assert unresolved(index) == []


def test_calls_into_classes_and_methods_are_unresolved():
    index = scan_text(
        """\
        class Report:
            def __init__(self, body):
                self.body = body

            def build(self, c):
                body = c.get("/invoices").json()
                self.render(body)
                return Report(body)

            def render(self, data):
                return data["x"]
        """
    )
    assert reads_at(index, "$.x") == []  # classes and methods are not followed ...
    flagged = unresolved(index)
    # ... so each call that hands the body to one is unresolved: render(), Report(), and the
    # attribute store self.body = body is not in this scope
    assert sorted(r.line for r in flagged) == [7, 8]
    assert {r.reason for r in flagged} == {"unsupported_construct"}


def test_attribute_store_is_unresolved():
    index = scan_text(
        """\
        class Client:
            def load(self, c):
                self.data = c.get("/invoices").json()
        """
    )
    (read,) = unresolved(index)
    assert read.reason == "unsupported_construct" and read.line == 3


def test_scan_derives_first_party_modules_from_code_paths(tmp_path, write_config):
    (tmp_path / "s.json").write_text("{}", encoding="utf-8")
    src = tmp_path / "src"
    (src / "app").mkdir(parents=True)
    (src / "helpers.py").write_text("def summarize(x):\n    return x\n", encoding="utf-8")
    (src / "app" / "__init__.py").write_text("", encoding="utf-8")
    (src / "app" / "util.py").write_text("def go(x):\n    return x\n", encoding="utf-8")
    (src / "skip_me.py").write_text("def skipped(x):\n    return x\n", encoding="utf-8")
    (src / "main.py").write_text(
        textwrap.dedent(
            """\
            import requests
            import helpers
            from app.util import go
            from skip_me import skipped

            def f(c):
                body = c.get("/invoices").json()
                helpers.summarize(body)
                go(body)
                skipped(body)
                requests.post("u", json=body)
            """
        ),
        encoding="utf-8",
    )
    config = write_config(CONFIG)
    index = scan(load_config(config))
    flagged = [r for r in unresolved(index) if r.file.name == "main.py"]
    assert sorted(r.line for r in flagged) == [8, 9, 10]  # `skip_me` is excluded but first-party
    assert {r.reason for r in flagged} == {"passed_out_of_module"}


def test_demo_consumer_golden(clean_env):
    index = scan(load_config(DEMO_DIR / "driftpilot.yaml"))
    billing = (DEMO_DIR / "consumer" / "billing.py").resolve()
    golden = {
        (21, "$.data", "subscript", "iterate"),
        (22, "$.has_more", "subscript", "bool_test"),
        (30, "$.data", "none", "iterate"),
        (31, "$.data[].customer_id", "subscript", "stored"),
        (31, "$.data[].customer_id", "subscript", "passed"),
        (31, "$.data[].amount", "subscript", "add_unknown"),
        (36, "$.data", "none", "iterate"),
        (36, "$.data[].number", "subscript", "concat_str"),
    }
    found = {(r.line, r.path, r.access, r.context) for r in index.reads}
    assert golden <= found
    (site,) = index.call_sites
    assert (site.file, site.line, site.endpoint_id, site.method, site.function) == (
        billing,
        18,
        "list_invoices",
        "GET",
        "fetch_invoices",
    )
    (auth,) = index.auth_sites
    assert (auth.line, auth.api, auth.kwarg, auth.key, auth.literal) == (
        18,
        "payflow",
        "params",
        "api_key",
        True,
    )
    (pagination,) = index.pagination_sites
    assert (pagination.api, pagination.endpoint_id) == ("payflow", "list_invoices")
    assert (pagination.request_param, pagination.response_field) == ("page", "$.has_more")
    assert unresolved(index) == []
    assert {r.path for r in index.reads} <= {
        "$.data",
        "$.data[]",
        "$.has_more",
        "$.data[].customer_id",
        "$.data[].amount",
        "$.data[].number",
    }
    assert index.warnings == []


# =========================================================================== D51: no silent loss
# Every way a response value can travel must end in a tracked read or an unresolved read,
# never in nothing. `tracked` cases must not add unresolved noise either.

TARGET = "$.data[].amount"
LOSS_HEAD = (
    "import json, copy, itertools, functools\n\n"
    "def f(c):\n    body = c.get('/invoices').json()\n    rows = body['data']\n"
)

TRACKED_FLOWS = {
    "enumerate with a tuple target": "for i, inv in enumerate(rows):\n    inv['amount']",
    "enumerate with start": "for i, inv in enumerate(rows, start=1):\n    inv['amount']",
    "enumerate with a name target": "for pair in enumerate(rows):\n    pair[1]['amount']",
    "enumerate in a comprehension": "[inv['amount'] for i, inv in enumerate(rows)]",
    "zip with a tuple target": "for a, inv in zip(range(3), rows):\n    inv['amount']",
    "zip of two tracked values": "for x, y in zip(rows, rows):\n    y['amount']",
    "sorted loop": "for inv in sorted(rows):\n    inv['amount']",
    "sorted with a key lambda": "for inv in sorted(rows, key=lambda i: i['amount']):\n    pass",
    "sorted then index": "s = sorted(rows)\ns[0]['amount']",
    "reversed": "for inv in reversed(rows):\n    inv['amount']",
    "list()": "for inv in list(rows):\n    inv['amount']",
    "tuple()": "for inv in tuple(rows):\n    inv['amount']",
    "set()": "for inv in set(rows):\n    inv['amount']",
    "iter()": "for inv in iter(rows):\n    inv['amount']",
    ".copy()": "for inv in rows.copy():\n    inv['amount']",
    "copy.deepcopy": "for inv in copy.deepcopy(rows):\n    inv['amount']",
    "list comprehension then loop": (
        "paid = [i for i in rows if i['status']]\nfor inv in paid:\n    inv['amount']"
    ),
    "generator then next": "first = next(i for i in rows)\nfirst['amount']",
    "next(iter())": "first = next(iter(rows))\nfirst['amount']",
    "max with a key lambda": "m = max(rows, key=lambda i: i['amount'])",
    "max then read": "m = max(rows)\nm['amount']",
    "min of several": "inv = rows[0]\nm = min(inv, inv)\nm['amount']",
    "filter with a lambda": "for inv in filter(lambda i: i['amount'], rows):\n    pass",
    "filter then read": "for inv in filter(None, rows):\n    inv['amount']",
    "map with a lambda": "list(map(lambda i: i['amount'], rows))",
    "map over two iterables": "list(map(lambda a, b: b['amount'], rows, rows))",
    "list.sort with a key": "rows.sort(key=lambda i: i['amount'])",
    "reduce": "functools.reduce(lambda a, i: a + i['amount'], rows, 0)",
    "list literal": "inv = rows[0]\nx = [inv]\nx[0]['amount']",
    "tuple literal and unpack": "inv = rows[0]\na, b = (inv, 1)\na['amount']",
    "star in a list": "for inv in [*rows]:\n    inv['amount']",
    "list concatenation": "both = [*rows] + [*rows]\nfor inv in both:\n    inv['amount']",
    "list slice": "lst = [rows[0]]\nfor inv in lst[1:]:\n    inv['amount']",
    "dict literal": "inv = rows[0]\nd = {'k': inv}\nd['k']['amount']",
    "dict comprehension": "d = {i['id']: i for i in rows}\nfor k in d:\n    d[k]['amount']",
    "dict values": "d = {i['id']: i for i in rows}\nfor v in d.values():\n    v['amount']",
    "dict items": "d = {i['id']: i for i in rows}\nfor k, v in d.items():\n    v['amount']",
    "dict get": "d = {i['id']: i for i in rows}\nd.get('x')['amount']",
    "sorted dict items": (
        "d = {i['id']: i for i in rows}\nfor k, v in sorted(d.items()):\n    v['amount']"
    ),
    "dict of a zip": "d = dict(zip(range(3), rows))\nfor v in d.values():\n    v['amount']",
    "dict(body) copy": "b2 = dict(body)\nb2['data'][0]['amount']",
    "dict spread": "b2 = {**body}\nb2['data'][0]['amount']",
    "dict.pop": "r = body.pop('data')\nr[0]['amount']",
    "dict.setdefault": "r = body.setdefault('data', [])\nr[0]['amount']",
    "dict.update": "d = {}\nd.update(body)\nd['data'][0]['amount']",
    "json.loads of resp.text": (
        "resp = c.get('/invoices')\nb = json.loads(resp.text)\nb['data'][0]['amount']"
    ),
    "json.loads of resp.content": (
        "resp = c.get('/invoices')\nb = json.loads(resp.content)\nb['data'][0]['amount']"
    ),
    "generator function": (
        "pass\n\ndef gen(c):\n"
        "    for inv in c.get('/invoices').json()['data']:\n        yield inv\n\n"
        "def use(c):\n    for x in gen(c):\n        x['amount']"
    ),
    "yield from": (
        "pass\n\ndef gen(c):\n    yield from c.get('/invoices').json()['data']\n\n"
        "def use(c):\n    for x in gen(c):\n        x['amount']"
    ),
    "map over a module function": (
        "pass\n\ndef amt(i):\n    return i['amount']\n\n"
        "def use(c):\n    return list(map(amt, c.get('/invoices').json()['data']))"
    ),
    "sorted with a module function key": (
        "pass\n\ndef by(i):\n    return i['amount']\n\n"
        "def use(c):\n    return sorted(c.get('/invoices').json()['data'], key=by)"
    ),
    "append of a list": "out = []\nout.append(rows)\nout[0][0]['amount']",
    "direct loop (control)": "for inv in rows:\n    inv['amount']",
}

FLAGGED_FLOWS = {
    "itertools.chain": "for inv in itertools.chain(rows, rows):\n    inv['amount']",
    "itertools.groupby": "for k, g in itertools.groupby(rows):\n    pass",
    "functools.partial": "g = functools.partial(print, rows)",
    "getattr": "v = getattr(body, 'data')",
    "slice of a tracked list": "for inv in rows[:10]:\n    inv['amount']",
    "a method returns the body": (
        "pass\n\nclass K:\n    def load(self, c):\n"
        "        return c.get('/invoices').json()['data']\n"
        "\ndef use(c, k):\n    for x in k.load(c):\n        x['amount']"
    ),
    "a method returns a response": (
        "pass\n\nclass K:\n    def load(self, c):\n        return c.get('/invoices')\n"
    ),
    "a nested function returns it": (
        "def inner():\n    return rows\nfor x in inner():\n    x['amount']"
    ),
    "a lambda returns it": "get = lambda: rows\nfor x in get():\n    x['amount']",
    "a list of lists": "inv = rows[0]\nx = [[inv]]",
    "appending a list to a dict": "d = {'k': [rows[0]]}",
    "map with a first-party callable": (
        "pass\n\nimport helpers\n\ndef use(c):\n"
        "    return list(map(helpers.fix, c.get('/invoices').json()['data']))"
    ),
    "map with a class": (
        "pass\n\nclass Row:\n    pass\n\ndef use(c):\n"
        "    return list(map(Row, c.get('/invoices').json()['data']))"
    ),
    "sorted with a first-party key": (
        "pass\n\nimport helpers\n\ndef use(c):\n"
        "    return sorted(c.get('/invoices').json()['data'], key=helpers.score)"
    ),
}


def loss_snippet(snippet: str) -> str:
    head = LOSS_HEAD
    if "\n\n" in snippet:
        first, rest = snippet.split("\n\n", 1)
        return head + textwrap.indent(first, "    ") + "\n\n" + rest + "\n"
    return head + textwrap.indent(snippet, "    ") + "\n"


@pytest.mark.parametrize("name", sorted(TRACKED_FLOWS))
def test_value_flows_are_tracked_without_noise(name):
    index = scan_text(loss_snippet(TRACKED_FLOWS[name]), endpoints=[LIST], first_party={"helpers"})
    assert index.warnings == []
    assert TARGET in paths(index), f"{name}: the read of {TARGET} was lost"
    assert unresolved(index) == [], f"{name}: tracked flows must not add unresolved reads"


@pytest.mark.parametrize("name", sorted(FLAGGED_FLOWS))
def test_flows_the_scanner_cannot_follow_are_flagged(name):
    index = scan_text(loss_snippet(FLAGGED_FLOWS[name]), endpoints=[LIST], first_party={"helpers"})
    assert index.warnings == []
    flagged = unresolved(index)
    assert flagged, f"{name}: the value was lost without any unresolved read"
    assert {r.reason for r in flagged} <= {
        "unsupported_construct",
        "passed_out_of_module",
        "dynamic_key",
    }


def test_enumerate_index_is_not_tracked():
    index = scan_text(
        loss_snippet("for i, inv in enumerate(rows):\n    print('#' + str(i), inv['amount'])")
    )
    assert reads_at(index, "$.data[]", access="none") == []  # `i` is a plain counter
    assert unresolved(index) == []


def test_zip_binds_each_target_to_its_own_iterable():
    index = scan_text(
        """\
        def f(c):
            a = c.get("/invoices").json()["data"]
            b = c.get("/invoices/7").json()["items"]
            for x, y in zip(a, b):
                x["from_a"]
                y["from_b"]
        """
    )
    assert {r.endpoint_id for r in reads_at(index, "$.data[].from_a")} == {"list_invoices"}
    assert reads_at(index, "$.items[].from_a") == []
    assert {r.endpoint_id for r in reads_at(index, "$.items[].from_b")} == {"get_invoice"}
    assert reads_at(index, "$.data[].from_b") == []


def test_dict_keys_the_user_writes_are_not_response_keys():
    source = (
        b"def f(c):\n"
        b'    inv = c.get("/invoices").json()["data"][0]\n'
        b'    d = {"mine": inv}\n'
        b'    return d["mine"]["amount"]\n'
    )
    index = scan_text(source)
    for read in index.reads:
        if read.path == "$.data[]" and read.access == "subscript":  # d["mine"]
            assert read.key_span is None  # "mine" is the user's key: a fixer must never edit it
    (amount,) = reads_at(index, "$.data[].amount")
    assert text_of(source, amount.key_span) == b'"amount"'


def test_nested_output_records_say_exactly_what_was_lost():
    index = scan_text(
        """\
        import json

        def export(c):
            out = []
            for inv in c.get("/invoices").json()["data"]:
                out.append({"id": inv["id"], "total": inv["amount"], "tags": [inv["a"], inv["b"]]})
            names = {i["id"]: i["name"] for i in c.get("/invoices").json()["data"]}
            total = sum(i["amount"] for i in c.get("/invoices").json()["data"])
            print(json.dumps(out), names, total, len(out), sorted(names), any(out))
        """
    )
    assert {"$.data[].id", "$.data[].amount", "$.data[].a", "$.data[].name"} <= paths(index)
    # A list inside a dict cannot be represented, so the fields that went into the record are
    # reported, each with its path, and no other field.
    lost = unresolved(index)
    assert lost and {r.reason for r in lost} == {"unsupported_construct"}
    assert {r.lost_path for r in lost} == {
        "$.data[].id",
        "$.data[].amount",
        "$.data[].a",
        "$.data[].b",
    }
    assert None not in {r.lost_path for r in lost}


def test_a_method_that_returns_a_scalar_field_is_also_flagged():
    # Cheap and safe: the scanner cannot tell a scalar from a container without the contract.
    index = scan_text(
        """\
        class Billing:
            def total(self, c):
                return c.get("/invoices").json()["total"]
        """
    )
    (read,) = unresolved(index)
    assert (read.reason, read.line) == ("unsupported_construct", 3)


def test_followed_functions_are_not_flagged_for_returning():
    index = scan_text(
        """\
        def fetch(c):
            return c.get("/invoices").json()["data"]

        def main(c):
            return [i["id"] for i in fetch(c)]
        """
    )
    assert unresolved(index) == []


def test_shadowed_builtins_are_not_followed():
    index = scan_text(
        """\
        def f(c, sorted):
            rows = c.get("/invoices").json()["data"]
            for inv in sorted(rows):
                inv["amount"]
        """
    )
    assert reads_at(index, "$.data[].amount") == []


def test_lambda_parameters_do_not_leak_between_unrelated_lambdas():
    index = scan_text(
        """\
        def f(c):
            rows = c.get("/invoices").json()["data"]
            key = lambda x: x["other"]
            return sorted(rows, key=lambda i: i["amount"])
        """
    )
    assert "$.data[].amount" in paths(index)
    assert "$.data[].other" not in paths(index)  # `key` is not applied to the rows


def test_unresolved_reads_from_the_flows_carry_the_endpoint():
    index = scan_text(loss_snippet(FLAGGED_FLOWS["itertools.chain"]), endpoints=[LIST])
    assert {(r.api, r.endpoint_id) for r in unresolved(index)} == {("payflow", "list_invoices")}
