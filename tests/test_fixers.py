"""Phase 7: the edit engine, the fixers, run_fix and the `fix` command (CLAUDE.md 4.11)."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import itertools
import json
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import DEMO_CONFIG_YAML

from driftpilot.classify import Finding, classify
from driftpilot.config import DriftConfig, load_config
from driftpilot.contract import ContractStore
from driftpilot.diff import Change, diff_contracts
from driftpilot.fixers import (
    FixOutcome,
    attach_suggestions,
    auth_move,
    pagination,
    rename_key,
    run_fix,
    type_coerce,
)
from driftpilot.fixers.edit import (
    Edit,
    EditError,
    FixResult,
    apply_edits,
    file_sha256,
    restore,
    splice,
    unified_patch,
)
from driftpilot.usage import UsageIndex, scan

QUERY = {"placement": "query", "name": "api_key", "scheme": None}
BEARER = {"placement": "header", "name": "Authorization", "scheme": "Bearer"}
XKEY = {"placement": "header", "name": "X-API-Key", "scheme": None}
PAGE = {"style": "page", "request_param": "page", "response_field": "$.has_more"}
CURSOR = {"style": "cursor", "request_param": "cursor", "response_field": "$.next_cursor"}

TWO_ENDPOINTS = DEMO_CONFIG_YAML.replace(
    "        params: {page: 1, limit: 2}\n",
    "        params: {page: 1, limit: 2}\n      - id: get_invoice\n        path: /invoices/{id}\n"
    "        path_params: {id: in_1}\n",
)


# --------------------------------------------------------------------------- shared helpers


@pytest.fixture
def cfg(clean_env, write_config) -> DriftConfig:
    return load_config(write_config(DEMO_CONFIG_YAML))


def write_py(cfg: DriftConfig, name: str, data: str | bytes) -> Path:
    path = cfg.config_dir / "consumer" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else textwrap.dedent(data).encode("utf-8"))
    return path.resolve()


def change(kind: str, path: str | None, *, endpoint: str = "list_invoices", **kw) -> Change:
    text = f"{endpoint}|{kind}|{path}|{kw.get('new_path')}|{kw.get('old')}|{kw.get('new')}"
    return Change(
        id=hashlib.sha1(text.encode()).hexdigest()[:12],
        api="payflow",
        endpoint_id=endpoint,
        kind=kind,  # type: ignore[arg-type]
        path=path,
        **kw,
    )


def rename(old="$.data[].amount", new="$.data[].amount_due", confidence=0.9) -> Change:
    return change(
        "field_renamed", old, new_path=new, old=["int"], new=["int"], confidence=confidence
    )


def retype(old: list[str], new: list[str], path="$.data[].number") -> Change:
    return change("type_changed", path, old=old, new=new)


def finding_for(cfg: DriftConfig, changed: Change) -> tuple[Finding, UsageIndex]:
    usage = scan(cfg)
    (finding,) = classify([changed], usage, cfg)
    return finding, usage


def apply_plan(path: Path, result: FixResult) -> str:
    return splice(path.read_bytes(), result.edits).decode("utf-8")


# --------------------------------------------------------------------------- edit engine


def edits_on(file: Path, *spans) -> list[Edit]:
    return [Edit(file, s, e, r) for s, e, r in spans]


def test_splice_multiple_edits_any_order():
    f = Path("x.py")
    source = b"0123456789"
    spans = [(6, 8, b"X"), (0, 2, b"AB"), (4, 4, b"-")]
    expected = b"AB23-45X89"
    for order in itertools.permutations(spans):
        assert splice(source, edits_on(f, *order)) == expected
    assert splice(source, []) == source


def test_splice_insert_before_a_replacement_at_the_same_offset():
    f = Path("x.py")
    assert splice(b"abcdef", edits_on(f, (2, 4, b"XY"), (2, 2, b"<"))) == b"ab<XYef"
    assert splice(b"abcdef", edits_on(f, (2, 4, b"XY"), (4, 4, b">"))) == b"abXY>ef"


@pytest.mark.parametrize(
    "spans",
    [
        [(2, 5, b"x"), (4, 6, b"y")],  # partial overlap
        [(2, 8, b"x"), (3, 4, b"y")],  # one inside the other
        [(3, 3, b"a"), (3, 3, b"b")],  # two inserts at one offset
        [(2, 6, b"x"), (4, 4, b"y")],  # an insert inside a replaced range
        [(2, 6, b"x"), (2, 6, b"y")],  # the same range twice
    ],
)
def test_overlapping_edits_rejected(spans):
    with pytest.raises(EditError):
        splice(b"0123456789", edits_on(Path("x.py"), *spans))


def test_touching_edits_are_not_overlapping():
    f = Path("x.py")
    assert splice(b"0123456789", edits_on(f, (2, 4, b"a"), (4, 6, b"b"))) == b"01ab6789"
    assert (
        splice(b"0123456789", edits_on(f, (2, 4, b"a"), (4, 4, b"b"), (2, 2, b"c")))
        == b"01cab456789"
    )


@pytest.mark.parametrize("span", [(-1, 2), (3, 2), (0, 99)])
def test_splice_rejects_bad_ranges(span):
    with pytest.raises(EditError):
        splice(b"0123", [Edit(Path("x.py"), span[0], span[1], b"")])


def roots_of(cfg: DriftConfig) -> list[Path]:
    return list(cfg.code.paths)


def test_preserves_crlf_and_utf8(cfg):
    """S6: only the target bytes change; CRLF, non-ASCII text and comments survive."""
    source = (
        "# café, naïve — ünïcode ✓ comment\r\n"
        "def f(inv):\r\n"
        '    x = inv["amount"]  # keep me: €\r\n'
        '    return x + "ß"\r\n'
    ).encode("utf-8")
    path = write_py(cfg, "u.py", source)
    start = source.index(b'"amount"')
    edit = Edit(path, start, start + len(b'"amount"'), b'"amount_due"')
    backup = apply_edits([edit], {path: file_sha256(source)}, allowed_roots=roots_of(cfg))
    new = path.read_bytes()
    assert new == source[:start] + b'"amount_due"' + source[start + len(b'"amount"') :]
    assert new.count(b"\r\n") == source.count(b"\r\n") == 4
    assert b"\n" not in new.replace(b"\r\n", b"")
    assert backup[path] == (source, new)


def test_invalid_python_rejected_file_untouched(cfg):
    source = b'def f(inv):\n    return inv["amount"]\n'
    path = write_py(cfg, "m.py", source)
    start = source.index(b"inv[")
    broken = Edit(path, start, start + 3, b"(((")
    with pytest.raises(EditError, match="m.py"):
        apply_edits([broken], {path: file_sha256(source)}, allowed_roots=roots_of(cfg))
    assert path.read_bytes() == source


def test_hash_mismatch_aborts(cfg):
    """S5: a file changed after the scan raises EditError, and nothing is written."""
    first = write_py(cfg, "a.py", b"x = 1\n")
    second = write_py(cfg, "b.py", b"y = 2\n")
    hashes = {first: file_sha256(b"x = 1\n"), second: file_sha256(b"y = 2\n")}
    second.write_bytes(b"y = 2  # edited meanwhile\n")
    edits = [Edit(first, 4, 5, b"9"), Edit(second, 4, 5, b"9")]
    with pytest.raises(EditError, match="changed since"):
        apply_edits(edits, hashes, allowed_roots=roots_of(cfg))
    assert first.read_bytes() == b"x = 1\n"
    assert second.read_bytes() == b"y = 2  # edited meanwhile\n"


def test_all_or_nothing_across_files(cfg):
    """S5: if the second file fails to parse, the first file is untouched too."""
    first = write_py(cfg, "a.py", b"x = 1\n")
    second = write_py(cfg, "b.py", b"y = 2\n")
    hashes = {first: file_sha256(b"x = 1\n"), second: file_sha256(b"y = 2\n")}
    edits = [Edit(first, 4, 5, b"9"), Edit(second, 4, 5, b"(")]
    with pytest.raises(EditError):
        apply_edits(edits, hashes, allowed_roots=roots_of(cfg))
    assert first.read_bytes() == b"x = 1\n" and second.read_bytes() == b"y = 2\n"


def test_a_failing_write_restores_the_files_already_written(cfg, monkeypatch):
    first = write_py(cfg, "a.py", b"x = 1\n")
    second = write_py(cfg, "b.py", b"y = 2\n")
    hashes = {first: file_sha256(b"x = 1\n"), second: file_sha256(b"y = 2\n")}
    import driftpilot.fixers.edit as edit_module

    real = edit_module._write_atomic
    calls = []

    def flaky(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk full")
        real(path, data)

    monkeypatch.setattr(edit_module, "_write_atomic", flaky)
    edits = [Edit(first, 4, 5, b"9"), Edit(second, 4, 5, b"9")]
    with pytest.raises(EditError, match="disk full"):
        apply_edits(edits, hashes, allowed_roots=roots_of(cfg))
    monkeypatch.undo()
    assert first.read_bytes() == b"x = 1\n" and second.read_bytes() == b"y = 2\n"


def test_outside_code_paths_rejected(cfg, tmp_path_factory):
    """S5: only files under code.paths may be edited."""
    elsewhere = tmp_path_factory.mktemp("outside") / "evil.py"
    elsewhere.write_bytes(b"x = 1\n")
    with pytest.raises(EditError, match="outside"):
        apply_edits(
            [Edit(elsewhere, 4, 5, b"9")],
            {elsewhere: file_sha256(b"x = 1\n")},
            allowed_roots=roots_of(cfg),
        )
    assert elsewhere.read_bytes() == b"x = 1\n"


def test_a_sibling_directory_with_a_common_prefix_is_outside(cfg):
    sibling = cfg.config_dir / "consumer_evil" / "x.py"
    sibling.parent.mkdir()
    sibling.write_bytes(b"x = 1\n")
    with pytest.raises(EditError, match="outside"):
        apply_edits(
            [Edit(sibling, 4, 5, b"9")],
            {sibling.resolve(): file_sha256(b"x = 1\n")},
            allowed_roots=roots_of(cfg),
        )


def test_edit_without_a_recorded_hash_is_rejected(cfg):
    path = write_py(cfg, "a.py", b"x = 1\n")
    with pytest.raises(EditError, match="scanned"):
        apply_edits([Edit(path, 4, 5, b"9")], {}, allowed_roots=roots_of(cfg))
    assert path.read_bytes() == b"x = 1\n"


def test_non_python_files_skip_the_parse_check(cfg):
    path = cfg.config_dir / "consumer" / "notes.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"hello (((\n")
    apply_edits(
        [Edit(path, 0, 5, b"bye")],
        {path.resolve(): file_sha256(b"hello (((\n")},
        allowed_roots=roots_of(cfg),
    )
    assert path.read_bytes() == b"bye (((\n"


def test_restore_writes_the_old_bytes_back(cfg):
    source = b"x = 1\r\ny = 2\r\n"
    path = write_py(cfg, "a.py", source)
    backup = apply_edits(
        [Edit(path, 4, 5, b"9")], {path: file_sha256(source)}, allowed_roots=roots_of(cfg)
    )
    assert path.read_bytes() != source
    restore(backup)
    assert path.read_bytes() == source


def test_no_temp_files_are_left_behind(cfg):
    source = b"x = 1\n"
    path = write_py(cfg, "a.py", source)
    before = sorted(p.name for p in path.parent.iterdir())
    backup = apply_edits(
        [Edit(path, 4, 5, b"9")], {path: file_sha256(source)}, allowed_roots=roots_of(cfg)
    )
    restore(backup)
    assert sorted(p.name for p in path.parent.iterdir()) == before


def test_unified_patch_format(cfg):
    source = b'def f(inv):\n    return inv["amount"]\n'
    path = write_py(cfg, "m.py", source)
    start = source.index(b'"amount"')
    backup = apply_edits(
        [Edit(path, start, start + 8, b'"amount_due"')],
        {path: file_sha256(source)},
        allowed_roots=roots_of(cfg),
    )
    patch = unified_patch(backup, cfg.config_dir)
    lines = patch.splitlines()
    assert lines[0] == "--- a/consumer/m.py"
    assert lines[1] == "+++ b/consumer/m.py"
    assert lines[2].startswith("@@")
    assert '-    return inv["amount"]' in lines
    assert '+    return inv["amount_due"]' in lines
    assert unified_patch({}, cfg.config_dir) == ""


def test_unified_patch_keeps_crlf_lines_intact(cfg):
    source = b'x = 1\r\ny = "caf\xc3\xa9"\r\n'
    path = write_py(cfg, "c.py", source)
    backup = apply_edits(
        [Edit(path, 4, 5, b"2")], {path: file_sha256(source)}, allowed_roots=roots_of(cfg)
    )
    patch = unified_patch(backup, cfg.config_dir)
    assert "-x = 1\r\n" in patch and "+x = 2\r\n" in patch
    assert 'y = "café"' in patch


# --------------------------------------------------------------------------- rename_key

RENAME_SRC = """\
    def f(client):
        body = client.get("/invoices").json()
        for inv in body["data"]:
            a = inv["amount"]
            b = inv.get('amount', 0)
            c = inv["amount"] + inv['amount']
        return a, b, c
    """


def test_rename_subscript_and_get(cfg):
    path = write_py(cfg, "m.py", RENAME_SRC)
    finding, usage = finding_for(cfg, rename())
    result = rename_key.plan(finding, usage, cfg)
    assert result.skipped_reason is None and len(result.edits) == 4
    new = apply_plan(path, result)
    assert 'a = inv["amount_due"]' in new
    assert "b = inv.get('amount_due', 0)" in new  # the quote character is kept
    assert "c = inv[\"amount_due\"] + inv['amount_due']" in new
    ast.parse(new)


def test_rename_leaves_unrelated_keys(cfg):
    source = """\
    def f(client, other):
        body = client.get("/invoices").json()
        record = {"amount": 1}  # amount stays here
        print("amount", other["amount"], record["amount"])
        for inv in body["data"]:
            total = inv["amount"]
        return total, body["data"], body.get("amount")
    """
    path = write_py(cfg, "m.py", source)
    finding, usage = finding_for(cfg, rename())
    result = rename_key.plan(finding, usage, cfg)
    new = apply_plan(path, result)
    expected = textwrap.dedent(source).replace('total = inv["amount"]', 'total = inv["amount_due"]')
    assert new == expected


def test_rename_nested_object_key(cfg):
    source = """\
    def f(client):
        body = client.get("/invoices").json()
        return body["customer"]["id"], body.get("customer")
    """
    path = write_py(cfg, "m.py", source)
    changed = change(
        "field_renamed",
        "$.customer",
        new_path="$.client",
        old=["object"],
        new=["object"],
        confidence=0.9,
    )
    finding, usage = finding_for(cfg, changed)
    new = apply_plan(path, rename_key.plan(finding, usage, cfg))
    assert 'body["client"]["id"], body.get("client")' in new


def test_rename_to_a_key_that_needs_no_escaping_only(cfg):
    path = write_py(cfg, "m.py", RENAME_SRC)
    for bad in ('$.data[].a"b', "$.data[].a\\b", "$.data[].a'b"):
        finding, usage = finding_for(cfg, rename(new=json_path(bad)))
        result = rename_key.plan(finding, usage, cfg)
        assert result.edits == [] and result.skipped_reason, bad
    assert path.read_bytes() == textwrap.dedent(RENAME_SRC).encode("utf-8")


def json_path(raw: str) -> str:
    """The canonical path of a key that is not an identifier."""
    prefix, _, key = raw.rpartition(".")
    return f"{prefix}[{json.dumps(key)}]"


@pytest.mark.parametrize(
    "literal",
    ['r"amount"', '"a" "mount"', '"amo\\x75nt"', 'b"amount"'],
)
def test_rename_skips_literals_that_are_not_plain_strings(cfg, literal):
    source = f"""\
    def f(client):
        for inv in client.get("/invoices").json()["data"]:
            x = inv[{literal}]
    """
    write_py(cfg, "m.py", source)
    finding, usage = finding_for(cfg, rename())
    result = rename_key.plan(finding, usage, cfg)
    if literal.startswith("b"):
        return  # a bytes key is not a string key: the scanner does not treat it as one
    assert result.edits == [] and result.skipped_reason, literal


def test_rename_skips_a_read_through_a_variable(cfg):
    write_py(
        cfg,
        "m.py",
        """\
        def f(client, key):
            for inv in client.get("/invoices").json()["data"]:
                x = inv[key]
                y = inv["amount"]
        """,
    )
    finding, usage = finding_for(cfg, rename())
    result = rename_key.plan(finding, usage, cfg)
    assert len(result.edits) == 1  # the literal one; `inv[key]` was already reported unresolved


def test_rename_with_no_literal_to_edit_is_skipped(cfg):
    write_py(
        cfg,
        "m.py",
        """\
        def f(client):
            amounts = {i["id"]: i for i in client.get("/invoices").json()["data"]}
            return amounts
        """,
    )
    finding, usage = finding_for(cfg, rename("$.data[].id", "$.data[].ident"))
    # the only read of `id` is the literal in the comprehension: that one is editable
    assert len(rename_key.plan(finding, usage, cfg).edits) == 1
    finding, usage = finding_for(cfg, rename("$.data[].zzz", "$.data[].yyy"))
    result = rename_key.plan(finding, usage, cfg)
    assert result.edits == [] and result.skipped_reason


def test_rename_skips_a_literal_shared_with_another_endpoint(clean_env, write_config):
    cfg = load_config(write_config(TWO_ENDPOINTS))
    write_py(
        cfg,
        "m.py",
        """\
        def f(client, one):
            body = client.get("/invoices").json() if one else client.get("/invoices/in_1").json()
            return body["amount"]
        """,
    )
    changed = change(
        "field_renamed",
        "$.amount",
        new_path="$.amount_due",
        old=["int"],
        new=["int"],
        confidence=0.9,
    )
    finding, usage = finding_for(cfg, changed)
    result = rename_key.plan(finding, usage, cfg)
    assert result.edits == []
    assert "another endpoint" in (result.skipped_reason or "")


def test_rename_suggestion_shows_each_place(cfg):
    write_py(cfg, "m.py", RENAME_SRC)
    finding, usage = finding_for(cfg, rename())
    suggestion = rename_key.plan(finding, usage, cfg).suggestion or ""
    assert 'consumer/m.py:4: inv["amount"]  ->  inv["amount_due"]' in suggestion


def test_rename_refuses_when_the_file_changed_since_the_scan(cfg):
    path = write_py(cfg, "m.py", RENAME_SRC)
    finding, usage = finding_for(cfg, rename())
    path.write_bytes(b"# edited\n" + path.read_bytes())
    result = rename_key.plan(finding, usage, cfg)
    assert result.edits == [] and "changed since" in (result.skipped_reason or "")


# --------------------------------------------------------------------------- type_coerce


def test_concat_wraps_str(cfg):
    path = write_py(
        cfg,
        "m.py",
        """\
        def labels(client):
            invoices = client.get("/invoices").json()["data"]
            return ["INV-" + inv["number"] for inv in invoices]
        """,
    )
    finding, usage = finding_for(cfg, retype(["str"], ["int"]))
    assert finding.fix.fixer == "type_coerce"
    result = type_coerce.plan(finding, usage, cfg)
    new = apply_plan(path, result)
    assert '"INV-" + str(inv["number"])' in new
    ast.parse(new)


@pytest.mark.parametrize(
    ("old", "cast"),
    [(["int"], "int"), (["float"], "float"), (["float", "int"], "float")],
)
def test_arithmetic_wraps_int_or_float(cfg, old, cast):
    path = write_py(
        cfg,
        "m.py",
        """\
        def total(client):
            return sum(inv["amount"] * 2 for inv in client.get("/invoices").json()["data"])
        """,
    )
    changed = retype(old, ["str"], path="$.data[].amount")
    finding, usage = finding_for(cfg, changed)
    new = apply_plan(path, type_coerce.plan(finding, usage, cfg))
    assert f'{cast}(inv["amount"]) * 2' in new


def test_wraps_a_name_use_too(cfg):
    path = write_py(
        cfg,
        "m.py",
        """\
        def f(client):
            for inv in client.get("/invoices").json()["data"]:
                n = inv["number"]
                return "INV-" + n
        """,
    )
    finding, usage = finding_for(cfg, retype(["str"], ["int"]))
    result = type_coerce.plan(finding, usage, cfg)
    # the binding `n = inv["number"]` is only stored, so this finding needs a person
    assert finding.fix.strategy == "assisted"
    assert apply_plan(path, result).count("str(") <= 1


def test_format_context_untouched(cfg):
    path = write_py(
        cfg,
        "m.py",
        """\
        def f(client):
            for inv in client.get("/invoices").json()["data"]:
                a = f"{inv['number']}"
                b = str(inv["number"])
                c = int(inv["number"])
        """,
    )
    finding, usage = finding_for(cfg, retype(["str"], ["int"]))
    result = type_coerce.plan(finding, usage, cfg)
    assert result.edits == [] and result.skipped_reason
    assert (
        path.read_bytes()
        == textwrap.dedent(
            """\
        def f(client):
            for inv in client.get("/invoices").json()["data"]:
                a = f"{inv['number']}"
                b = str(inv["number"])
                c = int(inv["number"])
        """
        ).encode()
    )


def test_type_coerce_does_not_guess_when_a_read_cannot_be_cast(cfg):
    write_py(
        cfg,
        "m.py",
        """\
        def f(client):
            for inv in client.get("/invoices").json()["data"]:
                if inv["number"] == "1001":
                    return "INV-" + inv["number"]
        """,
    )
    finding, usage = finding_for(cfg, retype(["str"], ["int"]))
    assert finding.fix.strategy == "assisted"
    result = type_coerce.plan(finding, usage, cfg)
    assert result.edits == [] and result.skipped_reason


def test_idempotent(cfg):
    path = write_py(
        cfg,
        "m.py",
        """\
        def labels(client):
            return ["INV-" + inv["number"] for inv in client.get("/invoices").json()["data"]]
        """,
    )
    changed = retype(["str"], ["int"])
    finding, usage = finding_for(cfg, changed)
    path.write_bytes(apply_plan(path, type_coerce.plan(finding, usage, cfg)).encode())
    fixed = path.read_bytes()
    finding, usage = finding_for(cfg, changed)
    assert finding.severity == "SAFE"
    again = type_coerce.plan(finding, usage, cfg)
    assert again.edits == []
    assert path.read_bytes() == fixed


def test_type_coerce_edits_are_insertions_only(cfg):
    write_py(
        cfg,
        "m.py",
        """\
        def f(client):
            rows = client.get("/invoices").json()["data"]
            return [("INV-" + inv["number"]).upper() for inv in rows]
        """,
    )
    finding, usage = finding_for(cfg, retype(["str"], ["int"]))
    result = type_coerce.plan(finding, usage, cfg)
    assert result.edits and all(e.start == e.end for e in result.edits)


# --------------------------------------------------------------------------- auth_move

AUTH_SRC = """\
    API_KEY = "k"

    def f(client, page):
        return {call}
    """


def auth_case(cfg, call: str, old=QUERY, new=BEARER):
    path = write_py(cfg, "m.py", textwrap.dedent(AUTH_SRC).replace("{call}", call))
    finding, usage = finding_for(cfg, change("auth_changed", None, old=old, new=new))
    return path, finding, usage


HEADER_ARG = 'headers={"Authorization": f"Bearer {API_KEY}"}'


@pytest.mark.parametrize(
    ("name", "call", "expected"),
    [
        (
            "first of several",
            'client.get("/invoices", params={"api_key": API_KEY, "page": page, "limit": 2})',
            f'client.get("/invoices", params={{"page": page, "limit": 2}}, {HEADER_ARG})',
        ),
        (
            "middle",
            'client.get("/invoices", params={"page": page, "api_key": API_KEY, "limit": 2})',
            f'client.get("/invoices", params={{"page": page, "limit": 2}}, {HEADER_ARG})',
        ),
        (
            "last of several",
            'client.get("/invoices", params={"page": page, "limit": 2, "api_key": API_KEY})',
            f'client.get("/invoices", params={{"page": page, "limit": 2}}, {HEADER_ARG})',
        ),
        (
            "only entry",
            'client.get("/invoices", params={"api_key": API_KEY})',
            f'client.get("/invoices", {HEADER_ARG})',
        ),
        (
            "only entry, more keywords after it",
            'client.get("/invoices", params={"api_key": API_KEY}, timeout=5)',
            f'client.get("/invoices", timeout=5, {HEADER_ARG})',
        ),
        (
            "only entry, a keyword before it",
            'client.get("/invoices", timeout=5, params={"api_key": API_KEY})',
            f'client.get("/invoices", timeout=5, {HEADER_ARG})',
        ),
        (
            "trailing comma",
            'client.get("/invoices", params={"page": page, "api_key": API_KEY,},)',
            f'client.get("/invoices", params={{"page": page,}}, {HEADER_ARG},)',
        ),
        (
            "url as a keyword",
            'client.get(url="/invoices", params={"api_key": API_KEY})',
            f'client.get(url="/invoices", {HEADER_ARG})',
        ),
        (
            "an expression as the value",
            'client.get("/invoices", params={"api_key": os.environ["K"]})',
            'client.get("/invoices", headers={"Authorization": "Bearer " + os.environ["K"]})',
        ),
    ],
)
def test_query_to_header_entry_positions(cfg, name, call, expected):
    path, finding, usage = auth_case(cfg, call)
    assert (finding.severity, finding.fix.fixer) == ("BREAKING", "auth_move"), name
    result = auth_move.plan(finding, usage, cfg)
    assert result.skipped_reason is None, name
    new = apply_plan(path, result)
    assert new == textwrap.dedent(AUTH_SRC).replace("{call}", expected), name
    ast.parse(new)


def test_query_to_header_in_a_multiline_call_keeps_the_other_keys_in_order(cfg):
    call = (
        'client.get(\n        "/invoices",\n        params={\n            "api_key": API_KEY,\n'
        '            "page": page,\n            "limit": 2,\n        },\n    )'
    )
    path, finding, usage = auth_case(cfg, call)
    new = apply_plan(path, auth_move.plan(finding, usage, cfg))
    tree = ast.parse(new)
    (call_node,) = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    keywords = {kw.arg: kw.value for kw in call_node.keywords}
    assert [k.value for k in keywords["params"].keys] == ["page", "limit"]
    assert [k.value for k in keywords["headers"].keys] == ["Authorization"]
    assert '"page": page,\n            "limit": 2,\n        }' in new  # layout of the rest kept


def test_merge_into_existing_headers_literal(cfg):
    path, finding, usage = auth_case(
        cfg,
        'client.get("/invoices", params={"api_key": API_KEY}, headers={"Accept": "json"})',
    )
    new = apply_plan(path, auth_move.plan(finding, usage, cfg))
    assert new == textwrap.dedent(AUTH_SRC).replace(
        "{call}",
        'client.get("/invoices", headers={"Authorization": f"Bearer {API_KEY}", "Accept": "json"})',
    )


def test_merge_into_an_empty_and_a_multiline_headers_literal(cfg):
    path, finding, usage = auth_case(
        cfg, 'client.get("/invoices", params={"api_key": API_KEY}, headers={})'
    )
    new = apply_plan(path, auth_move.plan(finding, usage, cfg))
    assert 'headers={"Authorization": f"Bearer {API_KEY}"})' in new

    call = (
        'client.get(\n        "/invoices",\n        params={"api_key": API_KEY},\n'
        '        headers={\n            "Accept": "json",\n        },\n    )'
    )
    path, finding, usage = auth_case(cfg, call)
    new = apply_plan(path, auth_move.plan(finding, usage, cfg))
    assert (
        'headers={\n            "Authorization": f"Bearer {API_KEY}",\n'
        '            "Accept": "json",\n'
        in new
    )
    ast.parse(new)


def test_client_constructor_site(cfg):
    path = write_py(
        cfg,
        "m.py",
        """\
        import httpx

        API_KEY = "k"
        client = httpx.Client(base_url="https://x.test", params={"api_key": API_KEY})

        def f():
            return client.get("/invoices")
        """,
    )
    finding, usage = finding_for(cfg, change("auth_changed", None, old=QUERY, new=BEARER))
    assert finding.fix.fixer == "auth_move"
    new = apply_plan(path, auth_move.plan(finding, usage, cfg))
    assert (
        'client = httpx.Client(base_url="https://x.test", '
        'headers={"Authorization": f"Bearer {API_KEY}"})' in new
    )


def test_non_literal_params_skipped(cfg):
    path, finding, usage = auth_case(cfg, 'client.get("/invoices", params=p)')
    before = path.read_bytes()
    result = auth_move.plan(finding, usage, cfg)
    assert result.edits == [] and result.skipped_reason
    assert path.read_bytes() == before


def test_one_dynamic_call_blocks_the_whole_move(cfg):
    write_py(
        cfg,
        "m.py",
        """\
        def f(client, p):
            client.get("/invoices", params={"api_key": KEY})
            client.get("/invoices", params=p)
        """,
    )
    finding, usage = finding_for(cfg, change("auth_changed", None, old=QUERY, new=BEARER))
    result = auth_move.plan(finding, usage, cfg)
    assert result.edits == [] and "variable" in (result.skipped_reason or "")


def test_a_non_literal_target_dict_is_skipped(cfg):
    path, finding, usage = auth_case(
        cfg, 'client.get("/invoices", params={"api_key": API_KEY}, headers=h)'
    )
    result = auth_move.plan(finding, usage, cfg)
    assert result.edits == [] and "headers" in (result.skipped_reason or "")


def test_header_to_query(cfg):
    for call, expected in [
        (
            'client.get("/invoices", headers={"Authorization": f"Bearer {API_KEY}"})',
            'client.get("/invoices", params={"api_key": API_KEY})',
        ),
        (
            'client.get("/invoices", headers={"Authorization": "Bearer " + API_KEY})',
            'client.get("/invoices", params={"api_key": API_KEY})',
        ),
        (
            'client.get("/invoices", params={"page": 1}, '
            'headers={"Authorization": f"Bearer {API_KEY}", "Accept": "json"})',
            'client.get("/invoices", params={"api_key": API_KEY, "page": 1}, '
            'headers={"Accept": "json"})',
        ),
    ]:
        path, finding, usage = auth_case(cfg, call, old=BEARER, new=QUERY)
        assert (finding.severity, finding.fix.fixer) == ("BREAKING", "auth_move"), call
        new = apply_plan(path, auth_move.plan(finding, usage, cfg))
        assert new == textwrap.dedent(AUTH_SRC).replace("{call}", expected), call


def test_header_without_a_scheme_to_query_and_back_to_a_named_header(cfg):
    path, finding, usage = auth_case(
        cfg, 'client.get("/invoices", headers={"X-API-Key": API_KEY})', old=XKEY, new=QUERY
    )
    new = apply_plan(path, auth_move.plan(finding, usage, cfg))
    assert 'client.get("/invoices", params={"api_key": API_KEY})' in new

    path, finding, usage = auth_case(
        cfg, 'client.get("/invoices", params={"api_key": API_KEY})', old=QUERY, new=XKEY
    )
    new = apply_plan(path, auth_move.plan(finding, usage, cfg))
    assert 'client.get("/invoices", headers={"X-API-Key": API_KEY})' in new


def test_header_to_query_skips_a_value_it_cannot_take_apart(cfg):
    path, finding, usage = auth_case(
        cfg,
        'client.get("/invoices", headers={"Authorization": make_header()})',
        old=BEARER,
        new=QUERY,
    )
    result = auth_move.plan(finding, usage, cfg)
    assert result.edits == [] and result.skipped_reason


def test_auth_move_after_the_fix_is_safe_and_idempotent(cfg):
    path, finding, usage = auth_case(cfg, 'client.get("/invoices", params={"api_key": API_KEY})')
    path.write_bytes(apply_plan(path, auth_move.plan(finding, usage, cfg)).encode())
    finding, usage = finding_for(cfg, change("auth_changed", None, old=QUERY, new=BEARER))
    assert finding.severity == "SAFE"
    assert auth_move.plan(finding, usage, cfg).edits == []


# --------------------------------------------------------------------------- pagination

LOOP_SRC = """\
    def fetch(client):
        page = 1
        while True:
            body = client.get("/invoices", params={"page": page, "limit": 2}).json()
            if not body["has_more"]:
                break
            page += 1
    """


def test_suggestion_mentions_new_param_and_field(cfg):
    path = write_py(cfg, "m.py", LOOP_SRC)
    before = path.read_bytes()
    finding, usage = finding_for(cfg, change("pagination_changed", None, old=PAGE, new=CURSOR))
    assert (finding.severity, finding.fix.fixer) == ("BREAKING", "pagination")
    result = pagination.plan(finding, usage, cfg)
    assert result.edits == []
    text = pagination.suggest(finding, usage, cfg)
    assert result.suggestion == text
    assert "cursor" in text and "next_cursor" in text
    assert "consumer/m.py:3" in text  # where the old loop is
    assert "page" in text and "has_more" in text  # what it did before
    assert 'body["next_cursor"]' in text
    assert "/invoices" in text
    ast.parse(text[text.index("cursor = None") :])  # the sketch is real Python
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("new", "needle"),
    [
        ({"style": "page", "request_param": "page", "response_field": "$.has_more"}, "page += 1"),
        ({"style": "offset", "request_param": "offset", "response_field": "$.offset"}, "offset +="),
        ({"style": "link", "request_param": None, "response_field": "header:Link"}, "links"),
        ({"style": "none", "request_param": None, "response_field": None}, "one request"),
        (
            {
                "style": "cursor",
                "request_param": "page_token",
                "response_field": "$.next_page_token",
            },
            "page_token",
        ),
    ],
)
def test_suggestion_for_every_style(cfg, new, needle):
    write_py(cfg, "m.py", LOOP_SRC)
    old = CURSOR if new["style"] == "page" else PAGE
    finding, usage = finding_for(cfg, change("pagination_changed", None, old=old, new=new))
    assert needle in pagination.suggest(finding, usage, cfg)


# --------------------------------------------------------------------------- suggestions


def test_attach_suggestions_fills_the_snippets(cfg):
    write_py(cfg, "m.py", textwrap.dedent(RENAME_SRC) + "\n" + textwrap.dedent(LOOP_SRC))
    usage = scan(cfg)
    changes = [
        rename(),
        change("pagination_changed", None, old=PAGE, new=CURSOR),
        rename("$.data[].zzz", "$.data[].yyy"),
        change("field_added", "$.data[].new", new=["str"]),
    ]
    findings = classify(changes, usage, cfg)
    assert all(f.fix.suggestion is None for f in findings)
    attach_suggestions(findings, usage, cfg)
    by_path = {(f.change.kind, f.change.path): f for f in findings}
    assert (
        'inv["amount"]  ->  inv["amount_due"]'
        in by_path["field_renamed", "$.data[].amount"].fix.suggestion
    )
    assert "next_cursor" in by_path["pagination_changed", None].fix.suggestion
    assert by_path["field_renamed", "$.data[].zzz"].fix.suggestion is None  # nothing reads it
    assert by_path["field_added", "$.data[].new"].fix.suggestion is None


def test_attach_suggestions_for_an_uncertain_rename(cfg):
    write_py(cfg, "m.py", RENAME_SRC)
    usage = scan(cfg)
    findings = classify([rename(confidence=0.5)], usage, cfg)
    assert findings[0].fix.strategy == "assisted"
    attach_suggestions(findings, usage, cfg)
    assert 'inv["amount_due"]' in (findings[0].fix.suggestion or "")


# --------------------------------------------------------------------------- run_fix & the CLI

STUB_OK = '{python} -c "import sys; sys.exit(0)"'
STUB_FAIL = '{python} -c "import sys; sys.exit(1)"'


def switch(provider, version: str) -> None:
    provider.post("/__admin/version", json={"version": version}).raise_for_status()


@pytest.fixture
def project(demo_workdir: Path, use_provider, run_cli, clean_env):
    """The demo project with a v1 baseline and the provider on v1."""
    provider = use_provider("v1")
    config = demo_workdir / "driftpilot.yaml"
    assert run_cli("snapshot", "-c", str(config)).exit_code == 0
    return SimpleNamespace(
        dir=demo_workdir,
        config=config,
        provider=provider,
        billing=demo_workdir / "consumer" / "billing.py",
        patch=demo_workdir / ".driftpilot" / "reports" / "fix.patch",
        run=run_cli,
    )


def set_verify(project, command: str | None) -> None:
    text = project.config.read_text(encoding="utf-8")
    old = 'verify:\n  test_command: "{python} -m pytest -q consumer"'
    assert old in text
    new = "verify: {}" if command is None else f"verify:\n  test_command: '{command}'"
    project.config.write_text(text.replace(old, new), encoding="utf-8")


def drift_to(project, version: str, *, baseline: str | None = None) -> None:
    """Move the provider to ``version`` and record what `check` sees. Optionally re-baseline."""
    if baseline is not None:
        switch(project.provider, baseline)
        assert project.run("snapshot", "-c", str(project.config), "--force").exit_code == 0
    switch(project.provider, version)
    assert project.run("check", "-c", str(project.config)).exit_code == 1


def consumer_bytes(project) -> dict[str, bytes]:
    return {
        p.name: p.read_bytes() for p in sorted((project.dir / "consumer").iterdir()) if p.is_file()
    }


def pipeline(workdir: Path):
    """What `fix` computes: the findings for (baseline, observed) against a fresh scan."""
    cfg = load_config(workdir / "driftpilot.yaml")
    store = ContractStore(cfg.state_dir)
    changes = []
    for baseline in store.all("baseline"):
        observed = store.load("observed", baseline.api, baseline.endpoint_id)
        changes += diff_contracts(baseline, observed)
    usage = scan(cfg)
    findings = classify(changes, usage, cfg)
    attach_suggestions(findings, usage, cfg)
    return cfg, findings, usage


_MODULE_COUNTER = itertools.count()


def import_billing(path: Path):
    spec = importlib.util.spec_from_file_location(f"fixed_billing_{next(_MODULE_COUNTER)}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fix_v2_end_to_end(project):
    drift_to(project, "v2")
    set_verify(project, STUB_OK)
    result = project.run("fix", "-c", str(project.config))
    assert result.exit_code == 0, result.output
    source = project.billing.read_text(encoding="utf-8")
    assert '"amount_due"' in source and 'str(inv["number"])' in source
    assert '"amount"' not in source.replace('"amount_due"', "")
    # the fixed consumer works against the v2 provider
    billing = import_billing(project.billing)
    invoices = billing.fetch_invoices(project.provider)
    assert billing.totals_by_customer(invoices) == {"cus_A": 2500, "cus_B": 2300}
    assert billing.invoice_labels(invoices) == [f"INV-{n}" for n in range(1001, 1006)]
    # nothing breaking is left
    _, findings, _ = pipeline(project.dir)
    assert not [f for f in findings if f.severity == "BREAKING"]
    # the patch describes exactly what changed
    patch = project.patch.read_text(encoding="utf-8")
    assert "--- a/consumer/billing.py" in patch and "+++ b/consumer/billing.py" in patch
    assert patch.count("\n+") >= 2 and "amount_due" in patch
    assert "fixed" in result.output.lower()


def test_fix_changes_only_the_target_tokens(project):
    drift_to(project, "v2")
    set_verify(project, STUB_OK)
    before = project.billing.read_bytes()
    assert project.run("fix", "-c", str(project.config)).exit_code == 0
    after = project.billing.read_bytes()
    expected = before.replace(b'inv["amount"]', b'inv["amount_due"]').replace(
        b'"INV-" + inv["number"]', b'"INV-" + str(inv["number"])'
    )
    assert after == expected


def test_fix_rolls_back_when_tests_fail(project):
    """S5: when the verify command fails, every file is byte-identical to before."""
    drift_to(project, "v2")
    set_verify(project, STUB_FAIL)
    before = consumer_bytes(project)
    result = project.run("fix", "-c", str(project.config))
    assert result.exit_code == 1, result.output
    assert consumer_bytes(project) == before
    assert "rolled back" in result.output.lower()
    assert project.patch.is_file()  # the attempted change is still written for review

    cfg, findings, usage = pipeline(project.dir)
    outcome = run_fix(
        cfg,
        findings,
        usage,
        runner=lambda *a, **k: SimpleNamespace(returncode=1, stdout="boom", stderr=""),
    )
    assert isinstance(outcome, FixOutcome)
    assert outcome.rolled_back is True
    assert outcome.verify_returncode == 1
    assert outcome.applied == []
    assert {f.id for f in findings if f.severity != "SAFE"} <= set(outcome.remaining)
    assert consumer_bytes(project) == before


def test_fix_dry_run(project):
    drift_to(project, "v2")
    set_verify(project, STUB_FAIL)  # never run in a dry run
    before = consumer_bytes(project)
    result = project.run("fix", "-c", str(project.config), "--dry-run")
    assert result.exit_code == 0, result.output
    assert consumer_bytes(project) == before
    assert "amount_due" in project.patch.read_text(encoding="utf-8")
    assert "dry run" in result.output.lower()


def test_fix_idempotent(project):
    drift_to(project, "v2")
    set_verify(project, STUB_OK)
    assert project.run("fix", "-c", str(project.config)).exit_code == 0
    fixed = consumer_bytes(project)
    again = project.run("fix", "-c", str(project.config))
    assert again.exit_code == 0, again.output
    assert consumer_bytes(project) == fixed
    assert "nothing to fix" in again.output.lower()


def test_fix_requires_observed(project):
    result = project.run("fix", "-c", str(project.config))
    assert result.exit_code == 2
    assert "run driftpilot check first" in result.output.replace("\n", " ")


def test_v3_partial_fix_rolls_back(project):
    """The auth edit is applied, the paging loop still fails the tests: all is rolled back."""
    drift_to(project, "v3", baseline="v2")
    set_verify(project, STUB_FAIL)
    before = consumer_bytes(project)

    seen = {}

    def runner(command, **kwargs):
        seen["billing"] = project.billing.read_text(encoding="utf-8")
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

    cfg, findings, usage = pipeline(project.dir)
    outcome = run_fix(cfg, findings, usage, runner=runner)
    assert 'headers={"Authorization": f"Bearer {API_KEY}"}' in seen["billing"]  # it was applied ...
    assert consumer_bytes(project) == before  # ... and then rolled back
    assert outcome.rolled_back and outcome.verify_returncode == 1
    paging = next(f for f in findings if f.change.kind == "pagination_changed")
    auth = next(f for f in findings if f.change.kind == "auth_changed")
    assert paging.id in outcome.remaining and auth.id in outcome.remaining
    assert "next_cursor" in (paging.fix.suggestion or "")
    assert outcome.notes[paging.id]

    result = project.run("fix", "-c", str(project.config))
    assert result.exit_code == 1, result.output
    assert consumer_bytes(project) == before
    assert "next_cursor" in result.output


def test_v3_auth_fix_alone_is_kept_when_the_tests_pass(project):
    drift_to(project, "v3", baseline="v2")
    set_verify(project, STUB_OK)
    result = project.run("fix", "-c", str(project.config))
    assert result.exit_code == 1, result.output  # the paging finding remains
    assert 'headers={"Authorization": f"Bearer {API_KEY}"}' in project.billing.read_text()
    assert "params={" in project.billing.read_text()
    assert "next_cursor" in result.output


def test_verify_runs_in_the_config_dir_with_the_timeout(project):
    drift_to(project, "v2")
    cfg, findings, usage = pipeline(project.dir)
    seen = {}

    def runner(command, **kwargs):
        seen.update(command=command, **kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    outcome = run_fix(cfg, findings, usage, runner=runner)
    assert outcome.verify_returncode == 0 and not outcome.rolled_back
    assert seen["shell"] is True
    assert Path(seen["cwd"]) == cfg.config_dir
    assert seen["timeout"] == cfg.verify.timeout_s
    assert seen["capture_output"] is True
    assert seen["command"] == cfg.resolved_test_command()
    assert len(outcome.applied) == 2
    assert outcome.patch.startswith("--- a/consumer/billing.py")


def test_no_verify_skips_the_command(project):
    drift_to(project, "v2")
    cfg, findings, usage = pipeline(project.dir)

    def runner(*a, **k):
        raise AssertionError("verify must not run")

    outcome = run_fix(cfg, findings, usage, verify=False, runner=runner)
    assert outcome.verify_returncode is None and not outcome.rolled_back
    assert len(outcome.applied) == 2
    assert "amount_due" in project.billing.read_text()


def test_no_test_command_configured_still_fixes_and_says_so(project):
    drift_to(project, "v2")
    set_verify(project, None)
    result = project.run("fix", "-c", str(project.config))
    assert result.exit_code == 0, result.output
    assert "no verify command" in result.output.lower()


def test_a_verify_timeout_rolls_back(project):
    drift_to(project, "v2")
    cfg, findings, usage = pipeline(project.dir)
    before = consumer_bytes(project)

    def runner(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    outcome = run_fix(cfg, findings, usage, runner=runner)
    assert outcome.rolled_back and outcome.applied == []
    assert any("timed out" in note for note in outcome.notes.values())
    assert consumer_bytes(project) == before


def test_a_fix_that_does_not_fix_is_rolled_back(project, monkeypatch):
    """Every finding counted as fixed must be SAFE on a fresh scan; otherwise roll back."""
    drift_to(project, "v2")
    cfg, findings, usage = pipeline(project.dir)
    before = consumer_bytes(project)
    source = project.billing.read_bytes()
    spot = source.index(b"def main")

    def useless(finding, usage, cfg):
        return FixResult(edits=[Edit(project.billing.resolve(), spot, spot, b"# touched\n")])

    monkeypatch.setattr(rename_key, "plan", useless)
    called = []

    def runner(*a, **k):
        called.append(1)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    outcome = run_fix(cfg, findings, usage, runner=runner)
    assert outcome.rolled_back and outcome.applied == []
    assert called == []  # the tests are not even run
    assert consumer_bytes(project) == before


def test_a_file_changed_since_the_scan_is_not_touched(project):
    drift_to(project, "v2")
    cfg, findings, usage = pipeline(project.dir)
    project.billing.write_bytes(b"# edited after the scan\n" + project.billing.read_bytes())
    before = consumer_bytes(project)
    outcome = run_fix(cfg, findings, usage, verify=False)
    assert outcome.applied == []
    assert consumer_bytes(project) == before
    assert any("changed since" in note for note in outcome.notes.values())


def test_conflicting_fixes_are_not_both_applied(cfg):
    """Two findings that edit the same bytes: the first wins, the other stays remaining."""
    path = write_py(
        cfg,
        "m.py",
        """\
        def f(client):
            for inv in client.get("/invoices").json()["data"]:
                return inv["amount"]
        """,
    )
    usage = scan(cfg)
    one = rename()
    two = rename(new="$.data[].total")
    findings = classify([one, two], usage, cfg)
    before = path.read_bytes()
    outcome = run_fix(cfg, findings, usage, verify=False, dry_run=True)
    assert len(outcome.applied) == 1 and len(outcome.remaining) == 1
    assert "conflict" in outcome.notes[outcome.remaining[0]]
    assert path.read_bytes() == before


def test_assisted_findings_stay_remaining_with_a_note(cfg):
    write_py(cfg, "m.py", RENAME_SRC)
    usage = scan(cfg)
    findings = classify(
        [rename(confidence=0.5), change("field_added", "$.x", new=["int"])], usage, cfg
    )
    attach_suggestions(findings, usage, cfg)
    outcome = run_fix(cfg, findings, usage, verify=False)
    assert outcome.applied == [] and not outcome.rolled_back
    (remaining,) = outcome.remaining
    assert remaining == findings[0].id and outcome.notes[remaining]


def test_nothing_to_fix_touches_nothing(cfg):
    write_py(cfg, "m.py", RENAME_SRC)
    usage = scan(cfg)
    findings = classify([change("field_added", "$.x", new=["int"])], usage, cfg)
    outcome = run_fix(cfg, findings, usage)
    assert outcome == FixOutcome([], [], {}, False, None, "")


def test_run_fix_with_llm_and_nothing_to_draft_asks_for_no_client(cfg):
    """Phase 9 replaced the phase 7 refusal of use_llm (D65): the flag is accepted now, and a
    client is only created when there is a finding for Claude to draft (see test_llm.py)."""

    def never():
        raise AssertionError("no finding is assisted, so no client is needed")

    outcome = run_fix(cfg, [], UsageIndex(), use_llm=True, llm_client_factory=never)
    assert outcome == FixOutcome([], [], {}, False, None, "")


def test_fix_llm_flag_is_accepted_by_the_cli(project, monkeypatch):
    """`--llm` no longer short-circuits: the usual checks (here, a missing `check`) still come
    first, and no client is created before there is something to draft."""
    from driftpilot.fixers import llm

    def never():
        raise AssertionError("no client may be created before there is anything to draft")

    monkeypatch.setattr(llm, "default_client_factory", never)
    result = project.run("fix", "-c", str(project.config), "--llm")
    assert result.exit_code == 2
    assert "run driftpilot check first" in result.output.replace("\n", " ")


def test_check_now_attaches_suggestions_to_the_report(project):
    drift_to(project, "v2")
    report = json.loads(
        (project.dir / ".driftpilot" / "reports" / "drift-report.json").read_text(encoding="utf-8")
    )
    by_kind = {f["change"]["kind"]: f for f in report["findings"]}
    assert 'inv["amount"]  ->  inv["amount_due"]' in by_kind["field_renamed"]["fix"]["suggestion"]
    assert 'str(inv["number"])' in by_kind["type_changed"]["fix"]["suggestion"]
    markdown = (project.dir / ".driftpilot" / "reports" / "drift-report.md").read_text(
        encoding="utf-8"
    )
    assert "```" in markdown


def test_fix_patch_contains_no_secret(project, monkeypatch):
    """S1: a credential written in the code must not be copied into the patch."""
    secret = "sk_test_SECRET123"
    monkeypatch.setenv("PAYFLOW_API_KEY", secret)
    text = project.config.read_text(encoding="utf-8")
    project.config.write_text(
        text.replace("${PAYFLOW_API_KEY:-demo-key}", secret), encoding="utf-8"
    )
    source = project.billing.read_text(encoding="utf-8")
    project.billing.write_text(
        source.replace(
            'API_KEY = os.environ.get("PAYFLOW_API_KEY", "demo-key")', f'API_KEY = "{secret}"'
        ),
        encoding="utf-8",
    )
    switch(project.provider, "v2")
    project.run("check", "-c", str(project.config))
    set_verify(project, STUB_OK)
    result = project.run("fix", "-c", str(project.config), "--dry-run")
    assert result.exit_code == 0, result.output
    assert secret not in project.patch.read_text(encoding="utf-8")
    assert secret not in result.output
