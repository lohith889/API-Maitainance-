"""Phase 6: classification (CLAUDE.md section 4.9)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from conftest import DEMO_CONFIG_YAML, DEMO_DIR

from driftpilot.classify import Finding, FixPlan, UsageRef, classify
from driftpilot.config import DriftConfig, load_config
from driftpilot.diff import Change, diff_contracts
from driftpilot.usage import (
    AuthSite,
    CallSite,
    FieldRead,
    PaginationSite,
    Span,
    UsageIndex,
    scan,
)

API, EP = "payflow", "list_invoices"
SPAN = Span(0, 1)


@pytest.fixture
def cfg(clean_env, write_config) -> DriftConfig:
    return load_config(write_config(DEMO_CONFIG_YAML))


@pytest.fixture
def billing(cfg) -> Path:
    return cfg.config_dir / "consumer" / "billing.py"


# --------------------------------------------------------------------------- builders


def change(
    kind: str,
    path: str | None = "$.data[].amount",
    *,
    old=None,
    new=None,
    new_path: str | None = None,
    confidence: float = 1.0,
    details: dict | None = None,
    endpoint: str = EP,
) -> Change:
    return Change(
        id=hashlib.sha1(f"{endpoint}|{kind}|{path}|{new_path}".encode()).hexdigest()[:12],
        api=API,
        endpoint_id=endpoint,
        kind=kind,
        path=path,
        new_path=new_path,
        old=old,
        new=new,
        confidence=confidence,
        details=details or {},
    )


def read(
    path: str | None,
    *,
    file: Path,
    access: str = "subscript",
    context: str = "other",
    line: int = 31,
    endpoint: str = EP,
    reason: str | None = None,
) -> FieldRead:
    return FieldRead(
        file=file,
        line=line,
        col=4,
        api=API,
        endpoint_id=endpoint,
        path=path,
        access=access,  # type: ignore[arg-type]
        context=context,  # type: ignore[arg-type]
        key_span=SPAN if access != "none" else None,
        expr_span=SPAN,
        function_span=None,
        reason=reason,
    )


def call_site(file: Path, endpoint: str = EP, line: int = 18) -> CallSite:
    return CallSite(file, line, 4, API, endpoint, "GET", SPAN, "fetch")


def auth_site(file: Path, kwarg: str, key: str, *, literal: bool = True, line: int = 18):
    return AuthSite(file, line, API, SPAN, kwarg, key, literal)  # type: ignore[arg-type]


def page_site(file: Path, request_param, response_field, line: int = 17) -> PaginationSite:
    return PaginationSite(file, line, API, EP, SPAN, request_param, response_field)


def usage_of(file: Path, *, reads=(), auth=(), pages=(), calls=None) -> UsageIndex:
    return UsageIndex(
        call_sites=[call_site(file)] if calls is None else list(calls),
        reads=list(reads),
        auth_sites=list(auth),
        pagination_sites=list(pages),
    )


def one(findings: list[Finding]) -> Finding:
    assert len(findings) == 1
    return findings[0]


def verdict(finding: Finding) -> tuple[str, str, str | None]:
    return (finding.severity, finding.fix.strategy, finding.fix.fixer)


QUERY = {"placement": "query", "name": "api_key", "scheme": None}
BEARER = {"placement": "header", "name": "Authorization", "scheme": "Bearer"}
PAGE = {"style": "page", "request_param": "page", "response_field": "$.has_more"}
CURSOR = {"style": "cursor", "request_param": "cursor", "response_field": "$.next_cursor"}


# --------------------------------------------------------------------------- the 20 rows


def test_matrix_row_1_unused_endpoint_is_safe(cfg, billing):
    other_only = usage_of(billing, calls=[call_site(billing, endpoint="get_invoice")])
    for kind, kwargs in [
        ("field_removed", {"old": ["int"]}),
        ("status_changed", {"path": None, "old": 200, "new": 500}),
        ("auth_changed", {"path": None, "old": QUERY, "new": BEARER}),
        ("pagination_changed", {"path": None, "old": PAGE, "new": CURSOR}),
        ("endpoint_unreachable", {"path": None, "old": 200, "new": {"status": None, "error": "x"}}),
    ]:
        finding = one(classify([change(kind, **kwargs)], other_only, cfg))
        assert verdict(finding) == ("SAFE", "none", None), kind


def test_matrix_row_2_field_added_is_safe(cfg, billing):
    usage = usage_of(billing, reads=[read("$.data[].amount", file=billing)])
    finding = one(classify([change("field_added", new=["int"])], usage, cfg))
    assert verdict(finding) == ("SAFE", "none", None)


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("field_removed", {"old": ["int"]}),
        ("field_renamed", {"old": ["int"], "new": ["int"], "new_path": "$.data[].amount_due"}),
        ("type_changed", {"old": ["str"], "new": ["int"]}),
        ("became_nullable", {"old": ["str"], "new": ["null", "str"]}),
        ("presence_dropped", {"old": 1.0, "new": 0.5}),
    ],
)
def test_matrix_row_3_no_affected_reads_is_safe(cfg, billing, kind, extra):
    usage = usage_of(
        billing,
        reads=[
            read("$.data[].other", file=billing),  # a different field of the same endpoint
            read("$.data[].amount_due", file=billing),  # the new name is not affected
        ],
    )
    finding = one(classify([change(kind, **extra)], usage, cfg))
    assert verdict(finding) == ("SAFE", "none", None)


def renamed(confidence: float, **details) -> Change:
    return change(
        "field_renamed",
        old=["int"],
        new=["int"],
        new_path="$.data[].amount_due",
        confidence=confidence,
        details=details,
    )


def test_matrix_row_4_confident_rename_is_auto(cfg, billing):
    usage = usage_of(billing, reads=[read("$.data[].amount", file=billing)])
    for confidence in (0.7, 0.9, 1.0):
        finding = one(classify([renamed(confidence)], usage, cfg))
        assert verdict(finding) == ("BREAKING", "auto", "rename_key"), confidence


def test_matrix_row_5_uncertain_rename_is_assisted(cfg, billing):
    usage = usage_of(billing, reads=[read("$.data[].amount", file=billing)])
    low = one(classify([renamed(0.69)], usage, cfg))
    assert verdict(low) == ("BREAKING", "assisted", "llm")
    typed = one(classify([renamed(0.9, type_change={"old": ["str"], "new": ["int"]})], usage, cfg))
    assert verdict(typed) == ("BREAKING", "assisted", "llm")
    assert "amount_due" in low.fix.description


def test_matrix_row_4_applies_to_descendant_reads_too(cfg, billing):
    obj = change(
        "field_renamed",
        "$.customer",
        old=["object"],
        new=["object"],
        new_path="$.client",
        confidence=0.9,
    )
    usage = usage_of(billing, reads=[read("$.customer.id", file=billing)])
    assert verdict(one(classify([obj], usage, cfg))) == ("BREAKING", "auto", "rename_key")


def test_matrix_row_6_removed_with_subscript_read_is_breaking(cfg, billing):
    usage = usage_of(billing, reads=[read("$.data[].amount", file=billing)])
    finding = one(classify([change("field_removed", old=["int"])], usage, cfg))
    assert verdict(finding) == ("BREAKING", "assisted", "llm")


@pytest.mark.parametrize("access", ["get", "none"])
def test_matrix_row_7_removed_with_only_soft_reads_is_risky(cfg, billing, access):
    usage = usage_of(billing, reads=[read("$.data[].amount", file=billing, access=access)])
    finding = one(classify([change("field_removed", old=["int"])], usage, cfg))
    assert verdict(finding) == ("RISKY", "assisted", "llm")


def test_matrix_row_9_became_nullable_is_risky(cfg, billing):
    usage = usage_of(billing, reads=[read("$.data[].amount", file=billing)])
    finding = one(
        classify([change("became_nullable", old=["int"], new=["int", "null"])], usage, cfg)
    )
    assert verdict(finding) == ("RISKY", "assisted", "llm")


def test_matrix_rows_10_and_11_presence_dropped(cfg, billing):
    drop = change("presence_dropped", old=1.0, new=0.5)
    strict = usage_of(billing, reads=[read("$.data[].amount", file=billing)])
    assert verdict(one(classify([drop], strict, cfg))) == ("RISKY", "assisted", "llm")
    soft = usage_of(billing, reads=[read("$.data[].amount", file=billing, access="get")])
    assert verdict(one(classify([drop], soft, cfg))) == ("SAFE", "none", None)


def test_matrix_rows_12_and_13_status_changed(cfg, billing):
    usage = usage_of(billing)
    ok = one(classify([change("status_changed", None, old=200, new=201)], usage, cfg))
    assert verdict(ok) == ("SAFE", "none", None)
    for new in (301, 404, 500):
        bad = one(classify([change("status_changed", None, old=200, new=new)], usage, cfg))
        assert verdict(bad) == ("BREAKING", "none", None), new
    from_error = one(classify([change("status_changed", None, old=404, new=200)], usage, cfg))
    assert verdict(from_error) == ("BREAKING", "none", None)


def auth_change() -> Change:
    return change("auth_changed", None, old=QUERY, new=BEARER)


def test_matrix_row_14_auth_already_migrated_is_safe(cfg, billing):
    usage = usage_of(billing, auth=[auth_site(billing, "headers", "authorization")])
    assert verdict(one(classify([auth_change()], usage, cfg))) == ("SAFE", "none", None)


def test_matrix_row_15_literal_old_placement_is_auto(cfg, billing):
    usage = usage_of(billing, auth=[auth_site(billing, "params", "api_key")])
    assert verdict(one(classify([auth_change()], usage, cfg))) == ("BREAKING", "auto", "auth_move")
    # a site that already uses the new placement does not turn an old one into "migrated"
    both = usage_of(
        billing,
        auth=[
            auth_site(billing, "params", "api_key"),
            auth_site(billing, "headers", "Authorization"),
        ],
    )
    assert verdict(one(classify([auth_change()], both, cfg))) == ("BREAKING", "auto", "auth_move")


def test_matrix_row_16_not_auto_fixable_is_assisted(cfg, billing):
    dynamic = usage_of(
        billing,
        auth=[
            auth_site(billing, "params", "api_key"),
            auth_site(billing, "params", "", literal=False, line=30),
        ],
    )
    assert verdict(one(classify([auth_change()], dynamic, cfg))) == ("BREAKING", "assisted", "llm")
    no_sites = usage_of(billing)
    assert verdict(one(classify([auth_change()], no_sites, cfg))) == ("BREAKING", "assisted", "llm")
    unrelated = usage_of(billing, auth=[auth_site(billing, "params", "token")])
    assert verdict(one(classify([auth_change()], unrelated, cfg))) == (
        "BREAKING",
        "assisted",
        "llm",
    )


def test_matrix_row_14_and_15_ignore_other_apis(cfg, billing):
    other_api = AuthSite(billing, 18, "other", SPAN, "params", "api_key", True)
    usage = usage_of(billing, auth=[other_api])
    assert verdict(one(classify([auth_change()], usage, cfg))) == ("BREAKING", "assisted", "llm")


def pagination_change() -> Change:
    return change("pagination_changed", None, old=PAGE, new=CURSOR)


def test_matrix_row_17_pagination_already_migrated_is_safe(cfg, billing):
    usage = usage_of(billing, pages=[page_site(billing, "cursor", "$.next_cursor")])
    assert verdict(one(classify([pagination_change()], usage, cfg))) == ("SAFE", "none", None)
    by_request_param_only = usage_of(billing, pages=[page_site(billing, "cursor", None)])
    finding = one(classify([pagination_change()], by_request_param_only, cfg))
    assert verdict(finding) == ("SAFE", "none", None)


def test_matrix_row_18_pagination_site_using_old_style(cfg, billing):
    usage = usage_of(billing, pages=[page_site(billing, "page", "$.has_more")])
    finding = one(classify([pagination_change()], usage, cfg))
    assert verdict(finding) == ("BREAKING", "assisted", "pagination")
    mixed = usage_of(
        billing,
        pages=[page_site(billing, "page", "$.has_more"), page_site(billing, "cursor", None, 40)],
    )
    assert verdict(one(classify([pagination_change()], mixed, cfg))) == (
        "BREAKING",
        "assisted",
        "pagination",
    )


def test_matrix_row_18_applies_to_any_pagination_site(cfg, billing):
    # a site using neither style still means the code paginates somehow
    usage = usage_of(billing, pages=[page_site(billing, "offset", None)])
    finding = one(classify([pagination_change()], usage, cfg))
    assert verdict(finding) == ("BREAKING", "assisted", "pagination")


def test_matrix_row_19_no_pagination_site_is_risky(cfg, billing):
    finding = one(classify([pagination_change()], usage_of(billing), cfg))
    assert verdict(finding) == ("RISKY", "none", None)


def test_matrix_row_20_unreachable_is_risky(cfg, billing):
    gone = change(
        "endpoint_unreachable", None, old=200, new={"status": 401, "error": "auth_failed"}
    )
    assert verdict(one(classify([gone], usage_of(billing), cfg))) == ("RISKY", "none", None)


# --------------------------------------------------------------------------- type_changed

PATH = "$.data[].number"
CONCAT, ARITH, ADD = "concat_str", "arithmetic", "add_unknown"

# (old, new, context, exact?, severity, coercible)
TYPE_CASES = [
    # descendant reads below a path that stopped being a container
    (["object"], ["str"], "other", False, "BREAKING", False),
    (["object"], ["int"], "stored", False, "BREAKING", False),
    # scalar -> object / array
    (["str"], ["object"], CONCAT, True, "BREAKING", False),
    (["int"], ["array"], ARITH, True, "BREAKING", False),
    (["str"], ["array"], ADD, True, "BREAKING", False),
    (["int"], ["object"], "format", True, "BREAKING", False),
    (["str"], ["object"], "numeric_cast", True, "BREAKING", False),
    (["str"], ["object"], "compare", True, "BREAKING", False),
    (["str"], ["array"], "iterate", True, "RISKY", False),
    (["str"], ["array"], "passed", True, "RISKY", False),
    (["str"], ["object"], "stored", True, "RISKY", False),
    (["str"], ["object"], "bool_test", True, "RISKY", False),
    (["str"], ["object"], "other", True, "RISKY", False),
    # scalar -> scalar
    (["str"], ["int"], "format", True, "SAFE", False),
    (["str"], ["int"], "numeric_cast", True, "SAFE", False),
    (["str"], ["int"], CONCAT, True, "BREAKING", True),
    (["str"], ["float"], CONCAT, True, "BREAKING", True),
    (["str"], ["int"], ADD, True, "BREAKING", True),
    (["str"], ["bool"], ADD, True, "BREAKING", True),
    (["int"], ["str"], ARITH, True, "BREAKING", True),
    (["float"], ["str"], ARITH, True, "BREAKING", True),
    (["float", "int"], ["str"], ARITH, True, "BREAKING", True),
    (["int"], ["str"], ADD, True, "BREAKING", True),
    (["int"], ["float", "str"], ARITH, True, "BREAKING", True),
    (["int"], ["float"], ARITH, True, "RISKY", False),
    (["int"], ["float"], ADD, True, "RISKY", False),
    (["float"], ["int"], ARITH, True, "SAFE", False),
    (["float"], ["int"], ADD, True, "SAFE", False),
    (["str"], ["int"], "compare", True, "RISKY", False),
    (["int"], ["str"], "bool_test", True, "RISKY", False),
    (["str"], ["int"], "iterate", True, "BREAKING", False),
    (["str"], ["bool"], "iterate", True, "BREAKING", False),
    (["int"], ["str"], "iterate", True, "RISKY", False),
    (["int"], ["float", "str"], "iterate", True, "RISKY", False),
    (["str"], ["int"], "passed", True, "RISKY", False),
    (["str"], ["int"], "stored", True, "RISKY", False),
    (["str"], ["int"], "other", True, "RISKY", False),
    # combinations no rule covers are never SAFE
    (["bool"], ["int"], ADD, True, "RISKY", False),
    (["int"], ["bool"], ARITH, True, "RISKY", False),
    (["int"], ["str"], CONCAT, True, "RISKY", False),
    (["object"], ["str"], "iterate", True, "RISKY", False),
]


@pytest.mark.parametrize(
    ("old", "new", "context", "exact", "severity", "coercible"),
    TYPE_CASES,
    ids=[f"{c[0]}->{c[1]}:{c[2]}{'' if c[3] else ':below'}" for c in TYPE_CASES],
)
def test_type_changed_per_read_rules(cfg, billing, old, new, context, exact, severity, coercible):
    read_path = PATH if exact else PATH + ".x"
    usage = usage_of(billing, reads=[read(read_path, file=billing, context=context)])
    finding = one(classify([change("type_changed", PATH, old=old, new=new)], usage, cfg))
    assert finding.severity == severity
    if severity == "SAFE":
        assert verdict(finding) == ("SAFE", "none", None)
    elif coercible:
        assert verdict(finding) == (severity, "auto", "type_coerce")
    else:
        assert verdict(finding) == (severity, "assisted", "llm")


def test_type_changed_severity_is_the_worst_read(cfg, billing):
    usage = usage_of(
        billing,
        reads=[
            read(PATH, file=billing, context="format", line=10),
            read(PATH, file=billing, context="passed", line=11),
            read(PATH, file=billing, context=CONCAT, line=12),
        ],
    )
    finding = one(classify([change("type_changed", PATH, old=["str"], new=["int"])], usage, cfg))
    assert finding.severity == "BREAKING"
    # the `passed` read is RISKY and not coercible, so the whole finding is assisted
    assert verdict(finding) == ("BREAKING", "assisted", "llm")


def test_type_coerce_auto_only_if_all_reads_coercible(cfg, billing):
    only_concat = usage_of(
        billing,
        reads=[
            read(PATH, file=billing, context=CONCAT, line=10),
            read(PATH, file=billing, context="format", line=11),  # SAFE reads never block auto
        ],
    )
    changed = change("type_changed", PATH, old=["str"], new=["int"])
    assert verdict(one(classify([changed], only_concat, cfg))) == (
        "BREAKING",
        "auto",
        "type_coerce",
    )
    with_compare = usage_of(
        billing,
        reads=[
            read(PATH, file=billing, context=CONCAT, line=10),
            read(PATH, file=billing, context="compare", line=11),
        ],
    )
    assert verdict(one(classify([changed], with_compare, cfg))) == ("BREAKING", "assisted", "llm")


# --------------------------------------------------------------------------- S7 and bookkeeping


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("field_removed", {"old": ["int"]}),
        (
            "field_renamed",
            {"old": ["int"], "new": ["int"], "new_path": "$.data[].amount_due", "confidence": 0.9},
        ),
        ("type_changed", {"old": ["str"], "new": ["int"]}),
        ("became_nullable", {"old": ["str"], "new": ["null", "str"]}),
        ("presence_dropped", {"old": 1.0, "new": 0.5}),
    ],
)
def test_unresolved_usage_is_risky(cfg, billing, kind, extra):
    """S7: unknown is never SAFE. A SAFE field change turns RISKY if usage can't be traced."""
    unresolved = read(None, file=billing, reason="passed_out_of_module", line=40, context="passed")
    usage = usage_of(billing, reads=[unresolved])
    path = "$.data[].amount" if kind != "type_changed" else PATH
    finding = one(classify([change(kind, path, **extra)], usage, cfg))
    assert verdict(finding) == ("RISKY", "assisted", "llm")
    assert finding.fix.description == "usage of this response could not be fully traced"
    assert [(u.line, u.path) for u in finding.usages] == [(40, None)]


def test_unresolved_usage_also_escalates_all_safe_type_changes(cfg, billing):
    usage = usage_of(
        billing,
        reads=[
            read(PATH, file=billing, context="format"),
            read(None, file=billing, reason="dynamic_key", line=40),
        ],
    )
    finding = one(classify([change("type_changed", PATH, old=["str"], new=["int"])], usage, cfg))
    assert verdict(finding) == ("RISKY", "assisted", "llm")


def test_unresolved_usage_does_not_touch_other_changes_or_endpoints(cfg, billing):
    unresolved = read(None, file=billing, reason="dynamic_key", line=40)
    other_endpoint = read(None, file=billing, reason="dynamic_key", endpoint="get_invoice")
    usage = usage_of(billing, reads=[other_endpoint])
    added = classify(
        [change("field_added", new=["int"])], usage_of(billing, reads=[unresolved]), cfg
    )
    assert verdict(one(added)) == ("SAFE", "none", None)
    status = classify(
        [change("status_changed", None, old=200, new=201)],
        usage_of(billing, reads=[unresolved]),
        cfg,
    )
    assert verdict(one(status)) == ("SAFE", "none", None)
    removed = classify([change("field_removed", old=["int"])], usage, cfg)
    assert verdict(one(removed)) == ("SAFE", "none", None)


def test_real_affected_reads_beat_the_escalation(cfg, billing):
    usage = usage_of(
        billing,
        reads=[
            read("$.data[].amount", file=billing, line=31),
            read(None, file=billing, reason="dynamic_key", line=40),
        ],
    )
    finding = one(classify([change("field_removed", old=["int"])], usage, cfg))
    assert verdict(finding) == ("BREAKING", "assisted", "llm")


def test_unused_endpoint_all_safe(cfg, billing):
    changes = [
        change("field_removed", old=["int"]),
        change("type_changed", PATH, old=["str"], new=["int"]),
        change("auth_changed", None, old=QUERY, new=BEARER),
    ]
    findings = classify(changes, UsageIndex(), cfg)
    assert [verdict(f) for f in findings] == [("SAFE", "none", None)] * 3


def test_webhook_endpoint_is_used_through_handler_reads(cfg, billing):
    only_reads = UsageIndex(reads=[read("$.data[].amount", file=billing)])
    finding = one(classify([change("field_removed", old=["int"])], only_reads, cfg))
    assert verdict(finding) == ("BREAKING", "assisted", "llm")


def test_finding_shape_and_usage_refs(cfg, billing):
    other = cfg.config_dir / "consumer" / "a_first.py"
    usage = usage_of(
        billing,
        reads=[
            read("$.data[].amount", file=billing, line=31, context="add_unknown"),
            read("$.data[].amount", file=other, line=5, access="none", context="iterate"),
            read("$.data[].amount", file=billing, line=7, access="get", context="stored"),
        ],
    )
    changed = renamed(0.9)
    finding = one(classify([changed], usage, cfg))
    assert finding.id == changed.id
    assert finding.change == changed
    assert finding.source == "probe"
    assert isinstance(finding.fix, FixPlan) and finding.fix.suggestion is None
    assert all(isinstance(u, UsageRef) for u in finding.usages)
    assert [(u.file, u.line, u.path, u.access, u.context) for u in finding.usages] == [
        ("consumer/a_first.py", 5, "$.data[].amount", "none", "iterate"),
        ("consumer/billing.py", 7, "$.data[].amount", "get", "stored"),
        ("consumer/billing.py", 31, "$.data[].amount", "subscript", "add_unknown"),
    ]


def test_usage_refs_for_auth_and_pagination_sites(cfg, billing):
    auth = classify(
        [auth_change()], usage_of(billing, auth=[auth_site(billing, "params", "api_key")]), cfg
    )
    (ref,) = one(auth).usages
    assert (ref.file, ref.line, ref.path, ref.access) == ("consumer/billing.py", 18, None, "params")
    pages = classify(
        [pagination_change()],
        usage_of(billing, pages=[page_site(billing, "page", "$.has_more")]),
        cfg,
    )
    (ref,) = one(pages).usages
    assert (ref.file, ref.line, ref.path) == ("consumer/billing.py", 17, None)


def test_usage_file_outside_the_config_dir_stays_absolute_posix(cfg, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere") / "x.py"
    usage = usage_of(elsewhere, reads=[read("$.data[].amount", file=elsewhere)])
    (ref,) = one(classify([change("field_removed", old=["int"])], usage, cfg)).usages
    assert ref.file == elsewhere.as_posix()


def test_sorted_output(cfg, billing):
    usage = usage_of(
        billing,
        reads=[
            read("$.data[].amount", file=billing),
            read("$.data[].number", file=billing, context=CONCAT),
            read("$.zzz", file=billing),
        ],
        calls=[call_site(billing), call_site(billing, endpoint="get_invoice")],
    )
    changes = [
        change("field_added", "$.data[].currency", new=["str"]),
        change("field_removed", "$.zzz", old=["int"]),
        change("field_removed", "$.data[].memo", old=["str"]),
        change("type_changed", PATH, old=["str"], new=["int"]),
        change("field_removed", "$.data[].amount", old=["int"]),
        change("field_removed", "$.a_unused", old=["int"], endpoint="get_invoice"),
        change("field_removed", "$.maybe", old=["int"]),
    ]
    usage.reads.append(read("$.maybe", file=billing, access="get"))
    findings = classify(changes, usage, cfg)
    order = [(f.severity, f.change.endpoint_id, f.change.path) for f in findings]
    rank = {"BREAKING": 0, "RISKY": 1, "SAFE": 2}
    assert order == sorted(order, key=lambda t: (rank[t[0]], t[1], t[2] or ""))
    assert [f.severity for f in findings] == (["BREAKING"] * 3 + ["RISKY"] + ["SAFE"] * 3)
    assert classify(list(reversed(changes)), usage, cfg) == findings


def test_classify_does_not_modify_its_inputs(cfg, billing):
    usage = usage_of(billing, reads=[read("$.data[].amount", file=billing)])
    changes = [change("field_removed", old=["int"])]
    snapshot = (
        list(usage.reads),
        list(usage.call_sites),
        [c.model_copy(deep=True) for c in changes],
    )
    first, second = classify(changes, usage, cfg), classify(changes, usage, cfg)
    assert first == second
    assert (usage.reads, usage.call_sites, changes) == snapshot


# --------------------------------------------------------------------------- the real pipeline


def test_demo_v1_to_v2(contract_for, cfg_demo):
    changes = diff_contracts(contract_for("v1"), contract_for("v2"))
    findings = classify(changes, scan(cfg_demo), cfg_demo)
    by_kind = {f.change.kind: f for f in findings}
    assert [f.severity for f in findings] == ["BREAKING", "BREAKING", "SAFE", "SAFE"]

    rename = by_kind["field_renamed"]
    assert verdict(rename) == ("BREAKING", "auto", "rename_key")
    assert [(u.file, u.line) for u in rename.usages] == [("consumer/billing.py", 31)]

    typed = by_kind["type_changed"]
    assert verdict(typed) == ("BREAKING", "auto", "type_coerce")
    assert [(u.file, u.line) for u in typed.usages] == [("consumer/billing.py", 36)]

    assert verdict(by_kind["field_removed"]) == ("SAFE", "none", None)  # memo
    assert verdict(by_kind["field_added"]) == ("SAFE", "none", None)  # currency


def test_demo_v2_to_v3(contract_for, cfg_demo):
    changes = diff_contracts(contract_for("v2"), contract_for("v3"))
    findings = classify(changes, scan(cfg_demo), cfg_demo)
    by_kind = {f.change.kind: f for f in findings}
    assert set(by_kind) == {"auth_changed", "pagination_changed"}
    assert verdict(by_kind["auth_changed"]) == ("BREAKING", "auto", "auth_move")
    assert verdict(by_kind["pagination_changed"]) == ("BREAKING", "assisted", "pagination")
    assert [(u.file, u.line) for u in by_kind["auth_changed"].usages] == [
        ("consumer/billing.py", 18)
    ]


def test_demo_v1_unchanged_has_no_findings(contract_for, cfg_demo):
    assert (
        classify(diff_contracts(contract_for("v1"), contract_for("v1")), scan(cfg_demo), cfg_demo)
        == []
    )


@pytest.fixture
def cfg_demo(clean_env) -> DriftConfig:
    return load_config(DEMO_DIR / "driftpilot.yaml")


# --------------------------------------------------------------------------- lost_path (D51)


def lost_read(billing, lost_path, line=40):
    base = read(None, file=billing, reason="unsupported_construct", line=line)
    from dataclasses import replace

    return replace(base, lost_path=lost_path)


@pytest.mark.parametrize(
    ("lost", "changed", "escalates"),
    [
        (None, "$.data[].amount", True),  # nothing known about it: any change may be hidden
        ("$.data[].a", "$.data[].amount", False),  # a sibling field: the lost value cannot matter
        ("$.data[].a", "$.meta.page", False),
        ("$.data[].a", "$.data[].a", True),  # the lost value itself
        ("$.data[]", "$.data[].amount", True),  # reads below the lost value may be hidden
        ("$.data[].a.b", "$.data[].a", True),  # the changed field is an ancestor of it
        ("$", "$.anything.at.all", True),  # the whole body was lost
    ],
)
def test_unresolved_read_only_escalates_changes_it_could_hide(
    cfg, billing, lost, changed, escalates
):
    usage = usage_of(billing, reads=[lost_read(billing, lost)])
    finding = one(classify([change("field_removed", changed, old=["int"])], usage, cfg))
    expected = ("RISKY", "assisted", "llm") if escalates else ("SAFE", "none", None)
    assert verdict(finding) == expected


def test_unrelated_lost_values_do_not_hide_a_real_finding(cfg, billing):
    usage = usage_of(
        billing,
        reads=[read("$.data[].amount", file=billing), lost_read(billing, "$.data[].a")],
    )
    finding = one(classify([change("field_removed", old=["int"])], usage, cfg))
    assert verdict(finding) == ("BREAKING", "assisted", "llm")
