"""Reports (CLAUDE.md section 4.10): terminal tables, a Markdown file that doubles as a PR body,
and a JSON file for machines.

Every text that reaches a file passes through ``redact`` (S1). Given the same findings and
``generated_at`` the Markdown and JSON files are byte-identical across runs and operating
systems: UTF-8, ``\\n`` newlines, sorted keys, and findings in a fixed order.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table
from rich.text import Text

from driftpilot.classify import Finding, UsageRef, relative_path, sort_findings
from driftpilot.diff import Change
from driftpilot.usage import UsageIndex

SCHEMA_VERSION = 1
REDACTED = "***"
_MIN_SECRET_LENGTH = 4
_STYLES = {"BREAKING": "bold red", "RISKY": "bold yellow", "SAFE": "bold green"}
_SECTIONS = (("BREAKING", "Breaking"), ("RISKY", "Risky"), ("SAFE", "Safe"))
_MAX_TERMINAL_USAGES = 3


def summarize(findings: Iterable[Finding]) -> dict[str, int]:
    counts = {"breaking": 0, "risky": 0, "safe": 0}
    for finding in findings:
        counts[finding.severity.lower()] += 1
    return counts


def redact(text: str, secrets: Iterable[str]) -> str:
    """Replace each secret of at least 4 characters with ``***`` (longest first)."""
    usable = sorted({s for s in secrets if len(s) >= _MIN_SECRET_LENGTH}, key=len, reverse=True)
    for secret in usable:
        text = text.replace(secret, REDACTED)
    return text


def summary_line(findings: Iterable[Finding]) -> str:
    counts = summarize(findings)
    return f"{counts['breaking']} breaking, {counts['risky']} risky, {counts['safe']} safe"


# --------------------------------------------------------------------------- terminal


def render_terminal(
    findings: list[Finding], console: Console, *, report_path: Path | None = None
) -> None:
    """Tables grouped by endpoint (BREAKING red, RISKY yellow, SAFE green), then a summary."""
    arrow = "→" if (console.encoding or "utf-8").lower().startswith("utf") else "->"
    ordered = sort_findings(findings)
    if not ordered:
        console.print("[green]No drift detected.[/]")
    by_endpoint: dict[tuple[str, str], list[Finding]] = {}
    for finding in ordered:
        by_endpoint.setdefault((finding.change.api, finding.change.endpoint_id), []).append(finding)
    for (api, endpoint), group in sorted(by_endpoint.items()):
        table = Table(title=Text(f"{api}.{endpoint}"), title_justify="left", expand=False)
        table.add_column("Severity", no_wrap=True)
        table.add_column("Change", overflow="fold")
        table.add_column("Fix", overflow="fold")
        table.add_column("Used at", no_wrap=True)
        for finding in group:
            table.add_row(
                Text(finding.severity, style=_STYLES[finding.severity]),
                Text(_change_text(finding, arrow)),
                Text(_fix_text(finding)),
                Text(_usage_text(finding.usages)),
            )
        console.print(table)

    line = Text("Summary: ")
    counts = summarize(ordered)
    for index, (key, severity) in enumerate(
        (("breaking", "BREAKING"), ("risky", "RISKY"), ("safe", "SAFE"))
    ):
        if index:
            line.append(", ")
        line.append(f"{counts[key]} {key}", style=_STYLES[severity])
    console.print(line, soft_wrap=True)
    if report_path is not None:
        console.print(Text(f"Report: {report_path}"), soft_wrap=True)


def _change_text(finding: Finding, arrow: str) -> str:
    """kind, then the field, then what changed, one per line."""
    change = finding.change
    kind = f"{change.kind} (runtime)" if finding.source == "runtime" else change.kind
    lines = [kind, _field_text(change, arrow), change_values(change, arrow)]
    return "\n".join(line for line in lines if line)


def _fix_text(finding: Finding) -> str:
    plan = finding.fix
    label = plan.strategy if plan.fixer is None else f"{plan.strategy} / {plan.fixer}"
    return f"{label}\n{plan.description}"


def _usage_text(usages: list[UsageRef]) -> str:
    places = list(dict.fromkeys(f"{u.file}:{u.line}" for u in usages))
    shown = places[:_MAX_TERMINAL_USAGES]
    if len(places) > len(shown):
        shown.append(f"+{len(places) - len(shown)} more")
    return "\n".join(shown)


# --------------------------------------------------------------------------- change text


def _field_text(change: Change, arrow: str = "→") -> str:
    if change.path is None:
        return ""
    if change.new_path is not None:
        return f"{change.path} {arrow} {change.new_path}"
    return change.path


def change_values(change: Change, arrow: str = "→") -> str:
    """``old → new`` in words: type names, a status, an auth placement or a pagination style."""
    old, new = change.old, change.new
    kind = change.kind
    if kind == "auth_changed":
        return f"{_auth_text(old)} {arrow} {_auth_text(new)}"
    if kind == "pagination_changed":
        return f"{_pagination_text(old)} {arrow} {_pagination_text(new)}"
    if kind == "endpoint_unreachable":
        detail = new if isinstance(new, dict) else {}
        return f"{old} {arrow} {detail.get('error')} (status {detail.get('status')})"
    if kind == "presence_dropped":
        return f"{_percent(old)} {arrow} {_percent(new)}"
    if kind == "status_changed":
        return f"{old} {arrow} {new}"
    if old is None:
        return _types_text(new)
    if new is None:
        return _types_text(old)
    return f"{_types_text(old)} {arrow} {_types_text(new)}"


def _types_text(types: Any) -> str:
    return "|".join(types) if isinstance(types, list) else str(types)


def _percent(value: Any) -> str:
    return f"{float(value):.0%}" if isinstance(value, (int, float)) else str(value)


def _auth_text(auth: Any) -> str:
    if not isinstance(auth, dict) or auth.get("placement") in (None, "none"):
        return "none"
    text = f"{auth['placement']} {auth.get('name')}"
    return f"{text} ({auth['scheme']})" if auth.get("scheme") else text


def _pagination_text(pagination: Any) -> str:
    if not isinstance(pagination, dict):
        return "none"
    style = pagination.get("style", "none")
    parts = []
    if pagination.get("request_param"):
        parts.append(f"request {pagination['request_param']}")
    if pagination.get("response_field"):
        parts.append(f"response {pagination['response_field']}")
    return f"{style} ({', '.join(parts)})" if parts else str(style)


# --------------------------------------------------------------------------- markdown


def write_markdown(
    findings: list[Finding], path: Path, *, generated_at: str, secrets: set[str]
) -> None:
    """A report that works as a PR body: summary, then Breaking / Risky / Safe sections."""
    ordered = sort_findings(findings)
    lines = [
        "# DriftPilot drift report",
        "",
        f"Generated: {generated_at}",
        "",
        f"**Summary:** {summary_line(ordered)}",
    ]
    if not ordered:
        lines += ["", "No drift detected."]
    for severity, title in _SECTIONS:
        section = [f for f in ordered if f.severity == severity]
        if not section:
            continue
        lines += ["", f"## {title}"]
        for finding in section:
            lines += ["", *_markdown_finding(finding)]
    _write_text(path, redact("\n".join(lines) + "\n", secrets))


def _markdown_finding(finding: Finding) -> list[str]:
    change, plan = finding.change, finding.fix
    heading = f"### {change.api}.{change.endpoint_id}: {change.kind}"
    if change.path is not None:
        heading += f" `{_field_text(change)}`"
    kind = f"`{change.kind}`"
    if change.kind == "field_renamed":
        kind += f" (confidence {change.confidence:.2f})"
    lines = [heading, "", f"- **Change:** {kind}"]
    if finding.source == "runtime":
        lines.append(
            "- **Source:** runtime (seen in real traffic, not by a probe). "
            "`driftpilot fix` acts on what a probe sees, so it applies once the change "
            "reaches the endpoint you probe."
        )
    values = change_values(change)
    if values:
        lines.append(f"- **Old → new:** {values}")
    places = list(dict.fromkeys(f"{u.file}:{u.line}" for u in finding.usages))
    if places:
        lines.append("- **Used at:** " + ", ".join(f"`{place}`" for place in places))
    label = plan.strategy if plan.fixer is None else f"{plan.strategy} · {plan.fixer}"
    lines.append(f"- **Fix:** {label}: {plan.description}")
    if plan.suggestion:
        lines += ["", "```", plan.suggestion.rstrip("\n"), "```"]
    return lines


# --------------------------------------------------------------------------- json


def write_json(
    findings: list[Finding], path: Path, *, generated_at: str, secrets: set[str]
) -> None:
    ordered = sort_findings(findings)
    document = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "summary": summarize(ordered),
        "findings": [f.model_dump(mode="json") for f in ordered],
    }
    _write_json(path, document, secrets)


def write_document(path: Path, document: dict[str, Any], *, secrets: set[str]) -> Path:
    """Write any JSON document the way the reports are written: redacted, sorted, UTF-8."""
    _write_json(path, document, secrets)
    return path


def usage_document(index: UsageIndex, root: Path) -> dict[str, Any]:
    """The scan as plain data: where things are, never byte spans."""

    def where(file: Path) -> str:
        return relative_path(file, root)

    return {
        "schema_version": SCHEMA_VERSION,
        "call_sites": [
            {
                "file": where(s.file),
                "line": s.line,
                "col": s.col,
                "api": s.api,
                "endpoint_id": s.endpoint_id,
                "method": s.method,
                "function": s.function,
            }
            for s in index.call_sites
        ],
        "reads": [
            {
                "file": where(r.file),
                "line": r.line,
                "col": r.col,
                "api": r.api,
                "endpoint_id": r.endpoint_id,
                "path": r.path,
                "access": r.access,
                "context": r.context,
                "reason": r.reason,
                "lost_path": r.lost_path,
            }
            for r in index.reads
        ],
        "auth_sites": [
            {
                "file": where(s.file),
                "line": s.line,
                "api": s.api,
                "kwarg": s.kwarg,
                "key": s.key,
                "literal": s.literal,
            }
            for s in index.auth_sites
        ],
        "pagination_sites": [
            {
                "file": where(s.file),
                "line": s.line,
                "api": s.api,
                "endpoint_id": s.endpoint_id,
                "request_param": s.request_param,
                "response_field": s.response_field,
            }
            for s in index.pagination_sites
        ],
        "warnings": list(index.warnings),
    }


def write_usage_json(
    index: UsageIndex, path: Path, *, root: Path, secrets: set[str]
) -> dict[str, Any]:
    """Write ``usage.json`` and return the (redacted) document that was written."""
    return _write_json(path, usage_document(index, root), secrets)


def _write_json(path: Path, document: dict[str, Any], secrets: set[str]) -> dict[str, Any]:
    clean = _redact_data(document, secrets)
    text = json.dumps(clean, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    _write_text(path, text)
    return clean


def _redact_data(node: Any, secrets: set[str]) -> Any:
    if isinstance(node, str):
        return redact(node, secrets)
    if isinstance(node, list):
        return [_redact_data(item, secrets) for item in node]
    if isinstance(node, dict):
        return {redact(str(k), secrets): _redact_data(v, secrets) for k, v in node.items()}
    return node


def _write_text(path: Path, text: str) -> None:
    """UTF-8 with ``\\n`` newlines on every OS, replaced atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
