"""Wrap reads whose field changed type in the cast that restores the old behavior.

``"INV-" + inv["number"]`` becomes ``"INV-" + str(inv["number"])`` when ``number`` turned from a
string into an int; ``inv["n"] * 2`` becomes ``int(inv["n"]) * 2`` when ``n`` turned into a
string. Only insertions are made (``str(`` before the read, ``)`` after it), so nothing inside
the read changes. A read that is already safe (inside ``str()``, ``int()`` or an f-string) gets
no edit, which also makes the fixer idempotent.
"""

from __future__ import annotations

from driftpilot.classify import Finding, relative_path, type_rule
from driftpilot.config import DriftConfig
from driftpilot.fixers.edit import Edit, FixResult, read_scanned
from driftpilot.shape import is_descendant
from driftpilot.usage import UsageIndex


def plan(finding: Finding, usage: UsageIndex, cfg: DriftConfig) -> FixResult:
    change = finding.change
    if change.kind != "type_changed" or change.path is None:
        return FixResult(edits=[], skipped_reason="this finding is not a type change")
    old, new = frozenset(change.old or ()), frozenset(change.new or ())
    endpoint = (change.api, change.endpoint_id)

    reads = []
    for read in usage.reads:
        if (read.api, read.endpoint_id) != endpoint or read.path is None:
            continue
        if read.path == change.path or is_descendant(read.path, change.path):
            reads.append(read)

    sources: dict = {}
    edits: list[Edit] = []
    lines: list[str] = []
    problems: list[str] = []
    seen = set()
    for read in sorted(reads, key=lambda r: (str(r.file), r.line, r.col)):
        where = f"{relative_path(read.file, cfg.config_dir)}:{read.line}"
        severity, cast = type_rule(old, new, read.context, exact=read.path == change.path)
        if severity == "SAFE":
            continue
        if cast is None:
            problems.append(f"{where}: no cast fixes a {read.context} use")
            continue
        marker = (read.file, read.expr_span)
        if marker in seen:
            continue
        seen.add(marker)
        if any(
            o.file == read.file
            and o.expr_span == read.expr_span
            and (o.api, o.endpoint_id) != endpoint
            for o in usage.reads
        ):
            problems.append(f"{where}: the same expression also reads another endpoint")
            continue
        if read.file not in sources:
            sources[read.file] = read_scanned(read.file, usage.file_hashes)
        source = sources[read.file]
        if source is None:
            problems.append(f"{where}: the file changed since the scan")
            continue
        expr = source[read.expr_span.start : read.expr_span.end].decode("utf-8", "replace")
        edits.append(
            Edit(read.file, read.expr_span.start, read.expr_span.start, f"{cast}(".encode())
        )
        edits.append(Edit(read.file, read.expr_span.end, read.expr_span.end, b")"))
        lines.append(f"{where}: {expr}  ->  {cast}({expr})")

    suggestion = "\n".join(lines) or None
    if problems:
        return FixResult(edits=[], suggestion=suggestion, skipped_reason="; ".join(problems))
    if not edits:
        return FixResult(edits=[], skipped_reason="no read needs a cast")
    return FixResult(edits=edits, suggestion=suggestion)
