"""Phase 6: reports (CLAUDE.md section 4.10)."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest
from rich.console import Console

from driftpilot.classify import Finding, FixPlan, UsageRef
from driftpilot.diff import Change
from driftpilot.report import (
    redact,
    render_terminal,
    summarize,
    write_json,
    write_markdown,
)

STAMP = "2026-12-16T09:30:00Z"
SECRET = "sk_test_SECRET123"


def finding(
    kind: str,
    severity: str,
    *,
    path: str | None = "$.data[].amount",
    new_path: str | None = None,
    old=None,
    new=None,
    endpoint: str = "list_invoices",
    strategy: str = "none",
    fixer: str | None = None,
    description: str = "No action needed.",
    suggestion: str | None = None,
    usages: list[UsageRef] | None = None,
    confidence: float = 1.0,
) -> Finding:
    change = Change(
        id=f"{abs(hash((kind, path, endpoint))) % 10**12:012d}",
        api="payflow",
        endpoint_id=endpoint,
        kind=kind,  # type: ignore[arg-type]
        path=path,
        new_path=new_path,
        old=old,
        new=new,
        confidence=confidence,
    )
    return Finding(
        id=change.id,
        change=change,
        severity=severity,  # type: ignore[arg-type]
        usages=usages or [],
        fix=FixPlan(
            strategy=strategy,  # type: ignore[arg-type]
            fixer=fixer,  # type: ignore[arg-type]
            description=description,
            suggestion=suggestion,
        ),
    )


def usage(file: str = "consumer/billing.py", line: int = 31, path: str | None = "$.data[].amount"):
    return UsageRef(file=file, line=line, col=4, path=path, access="subscript", context="other")


@pytest.fixture
def findings() -> list[Finding]:
    return [
        finding(
            "field_renamed",
            "BREAKING",
            new_path="$.data[].amount_due",
            old=["int"],
            new=["int"],
            confidence=0.9,
            strategy="auto",
            fixer="rename_key",
            description="Rename the key amount -> amount_due in 1 place.",
            suggestion='inv["amount_due"]',
            usages=[usage()],
        ),
        finding(
            "field_removed",
            "RISKY",
            path="$.data[].tip",
            old=["int"],
            strategy="assisted",
            fixer="llm",
            description="The field is gone; .get() returns None now.",
            usages=[usage(line=40, path="$.data[].tip")],
        ),
        finding("field_added", "SAFE", path="$.data[].currency", new=["str"]),
        finding(
            "type_changed",
            "SAFE",
            path="$.data[].number",
            old=["str"],
            new=["int"],
            endpoint="get_invoice",
        ),
    ]


def test_summarize(findings):
    assert summarize(findings) == {"breaking": 1, "risky": 1, "safe": 2}
    assert summarize([]) == {"breaking": 0, "risky": 0, "safe": 0}


def test_markdown_sections(findings, tmp_path):
    path = tmp_path / "out" / "drift-report.md"
    write_markdown(findings, path, generated_at=STAMP, secrets=set())
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# DriftPilot drift report\n")
    assert STAMP in text
    assert "1 breaking, 1 risky, 2 safe" in text
    assert text.index("## Breaking") < text.index("## Risky") < text.index("## Safe")
    assert "field_renamed" in text and "$.data[].amount → $.data[].amount_due" in text
    assert "consumer/billing.py:31" in text and "consumer/billing.py:40" in text
    assert "Rename the key amount -> amount_due in 1 place." in text
    assert "auto" in text and "rename_key" in text
    assert '```\ninv["amount_due"]\n```' in text  # the suggestion sits in a fenced block
    assert "str → int" in text and "int → int" in text
    assert "payflow.get_invoice" in text
    assert "\r" not in text


def test_markdown_omits_empty_sections(findings, tmp_path):
    only_safe = [f for f in findings if f.severity == "SAFE"]
    path = tmp_path / "r.md"
    write_markdown(only_safe, path, generated_at=STAMP, secrets=set())
    text = path.read_text(encoding="utf-8")
    assert "## Safe" in text
    assert "## Breaking" not in text and "## Risky" not in text
    assert "0 breaking, 0 risky, 2 safe" in text


def test_markdown_without_findings(tmp_path):
    path = tmp_path / "r.md"
    write_markdown([], path, generated_at=STAMP, secrets=set())
    text = path.read_text(encoding="utf-8")
    assert "No drift detected" in text
    assert "## " not in text


def test_markdown_non_field_changes_are_readable(tmp_path):
    items = [
        finding(
            "auth_changed",
            "BREAKING",
            path=None,
            old={"placement": "query", "name": "api_key", "scheme": None},
            new={"placement": "header", "name": "Authorization", "scheme": "Bearer"},
        ),
        finding(
            "pagination_changed",
            "BREAKING",
            path=None,
            old={"style": "page", "request_param": "page", "response_field": "$.has_more"},
            new={"style": "cursor", "request_param": "cursor", "response_field": "$.next_cursor"},
        ),
        finding("status_changed", "BREAKING", path=None, old=200, new=404),
        finding(
            "endpoint_unreachable",
            "RISKY",
            path=None,
            old=200,
            new={"status": 401, "error": "auth_failed"},
        ),
    ]
    path = tmp_path / "r.md"
    write_markdown(items, path, generated_at=STAMP, secrets=set())
    text = path.read_text(encoding="utf-8")
    assert "query api_key → header Authorization (Bearer)" in text
    assert "page (request page, response $.has_more) → cursor" in text
    assert "200 → 404" in text
    assert "auth_failed" in text and "401" in text


def test_json_structure(findings, tmp_path):
    path = tmp_path / "drift-report.json"
    write_json(findings, path, generated_at=STAMP, secrets=set())
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert list(data) == sorted(data)  # sorted keys
    assert data["schema_version"] == 1
    assert data["generated_at"] == STAMP
    assert data["summary"] == {"breaking": 1, "risky": 1, "safe": 2}
    assert len(data["findings"]) == 4
    parsed = [Finding.model_validate(item) for item in data["findings"]]
    assert {f.id for f in parsed} == {f.id for f in findings}
    assert [f.severity for f in parsed] == ["BREAKING", "RISKY", "SAFE", "SAFE"]
    assert raw.endswith("\n") and "\r" not in raw


def test_deterministic_given_timestamp(findings, tmp_path):
    outputs = []
    for name, order in (("a", findings), ("b", list(reversed(findings)))):
        md, js = tmp_path / f"{name}.md", tmp_path / f"{name}.json"
        write_markdown(order, md, generated_at=STAMP, secrets={SECRET})
        write_json(order, js, generated_at=STAMP, secrets={SECRET})
        outputs.append((md.read_bytes(), js.read_bytes()))
    assert outputs[0] == outputs[1]
    other = tmp_path / "c.json"
    write_json(findings, other, generated_at="2027-01-01T00:00:00Z", secrets=set())
    assert other.read_bytes() != outputs[0][1]


def render(findings, **kwargs) -> str:
    console = Console(record=True, width=120, file=io.StringIO(), force_terminal=False)
    render_terminal(findings, console, **kwargs)
    return console.export_text()


def test_terminal_render(findings):
    text = render(findings, report_path=Path("/tmp/x/drift-report.md"))
    for word in ("BREAKING", "RISKY", "SAFE"):
        assert word in text
    assert "payflow.list_invoices" in text and "payflow.get_invoice" in text
    assert "field_renamed" in text and "$.data[].amount_due" in text
    assert "consumer/billing.py:31" in text
    assert re.search(r"1 breaking, 1 risky, 2 safe", text)
    assert "drift-report.md" in text


def test_terminal_render_without_findings():
    text = render([])
    assert "No drift detected" in text
    assert "0 breaking, 0 risky, 0 safe" in text


def test_terminal_render_survives_markup_lookalikes():
    tricky = finding(
        "field_removed",
        "BREAKING",
        path='$["[red]x"][]',
        old=["str"],
        description="[bold]not markup[/bold] and [/] too",
        usages=[usage(path="$.a[]")],
    )
    text = render([tricky])
    assert "[bold]not markup[/bold]" in text
    assert '$["[red]x"][]' in text


def test_terminal_render_in_a_narrow_console(findings):
    console = Console(record=True, width=60, file=io.StringIO(), force_terminal=False)
    render_terminal(findings, console)
    assert "BREAKING" in console.export_text()


def test_no_secret_in_reports(tmp_path):
    """S1: text containing the secret is written as *** in both the md and json reports."""
    leaky = finding(
        "field_removed",
        "BREAKING",
        path=f"$.data[].{SECRET}" if False else "$.data[].tip",
        old=["int"],
        strategy="assisted",
        fixer="llm",
        description=f"Update the call that sends {SECRET} in the query",
        suggestion=f'client.get("/x", params={{"api_key": "{SECRET}"}})',
        usages=[usage(file=f"consumer/{SECRET}.py")],
    )
    md, js = tmp_path / "r.md", tmp_path / "r.json"
    write_markdown([leaky], md, generated_at=STAMP, secrets={SECRET})
    write_json([leaky], js, generated_at=STAMP, secrets={SECRET})
    for path in (md, js):
        text = path.read_text(encoding="utf-8")
        assert SECRET not in text
        assert "***" in text
    assert (
        json.loads(js.read_text(encoding="utf-8"))["findings"][0]["fix"]["suggestion"].count("***")
        == 1
    )


def test_redact():
    assert redact(f"a {SECRET} b {SECRET}", {SECRET}) == "a *** b ***"
    assert redact("key=abcd", {"abcd"}) == "key=***"
    assert redact("short abc", {"abc"}) == "short abc"  # under 4 characters: left alone
    assert redact("nothing here", {SECRET}) == "nothing here"
    assert redact("x", set()) == "x"
    # a longer secret that contains a shorter one is replaced whole
    assert redact("tok_abcdef", {"abcd", "tok_abcdef"}) == "***"
    assert redact("multi\nline " + SECRET, {SECRET}) == "multi\nline ***"
