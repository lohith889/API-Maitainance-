"""Rename the key literal in every read of a renamed field (CLAUDE.md section 4.11).

Only the string literal of the last key changes: ``inv["amount"]`` becomes ``inv["amount_due"]``
and ``inv.get('amount', 0)`` becomes ``inv.get('amount_due', 0)``, with the quote character kept.
If any of the literals cannot be edited safely (a prefix, an escape, implicit concatenation, a
literal shared with another endpoint) nothing is edited and the reason is reported.
"""

from __future__ import annotations

from pathlib import Path

from driftpilot.classify import Finding, relative_path
from driftpilot.config import DriftConfig
from driftpilot.fixers.edit import Edit, FixResult, read_scanned
from driftpilot.shape import ITEM, last_segment
from driftpilot.usage import FieldRead, Span, UsageIndex

_QUOTES = (0x22, 0x27)  # " and '


def plan(finding: Finding, usage: UsageIndex, cfg: DriftConfig) -> FixResult:
    change = finding.change
    if change.kind != "field_renamed" or change.path is None or change.new_path is None:
        return _skip("this finding is not a rename")
    old_key, new_key = last_segment(change.path), last_segment(change.new_path)
    if old_key is None or new_key is None or ITEM in (old_key, new_key):
        return _skip("the rename does not name an object key")
    if not _can_embed(new_key):
        return _skip(f"the new key {new_key!r} needs escaping in a string literal")

    endpoint = (change.api, change.endpoint_id)
    reads = [
        r
        for r in usage.reads
        if (r.api, r.endpoint_id) == endpoint and r.path == change.path and r.key_span is not None
    ]
    if not reads:
        return _skip("no key literal reads this field (it is read through a variable)")

    sources: dict[Path, bytes | None] = {}
    edits: list[Edit] = []
    lines: list[str] = []
    problems: list[str] = []
    done: set[tuple[Path, Span]] = set()
    for read in sorted(reads, key=lambda r: (str(r.file), r.line, r.col)):
        assert read.key_span is not None
        marker = (read.file, read.key_span)
        if marker in done:
            continue
        done.add(marker)
        where = f"{relative_path(read.file, cfg.config_dir)}:{read.line}"
        if any(
            o.file == read.file
            and o.key_span == read.key_span
            and (o.api, o.endpoint_id) != endpoint
            for o in usage.reads
        ):
            problems.append(f"{where}: the same literal also reads another endpoint")
            continue
        if read.file not in sources:
            sources[read.file] = read_scanned(read.file, usage.file_hashes)
        source = sources[read.file]
        if source is None:
            problems.append(f"{where}: the file changed since the scan")
            continue
        quote = _plain_literal(source[read.key_span.start : read.key_span.end], old_key)
        if quote is None:
            problems.append(f"{where}: the key is not a plain string literal")
            continue
        literal = bytes([quote]) + new_key.encode("utf-8") + bytes([quote])
        edits.append(Edit(read.file, read.key_span.start, read.key_span.end, literal))
        lines.append(f"{where}: {_before_after(source, read, literal)}")

    suggestion = "\n".join(lines) or None
    if problems:
        return FixResult(edits=[], suggestion=suggestion, skipped_reason="; ".join(problems))
    return FixResult(edits=edits, suggestion=suggestion)


def _skip(reason: str) -> FixResult:
    return FixResult(edits=[], skipped_reason=reason)


def _can_embed(key: str) -> bool:
    """A key that can sit between quotes with no escaping."""
    return bool(key) and all(ch.isprintable() and ch not in "\"'\\" for ch in key)


def _plain_literal(literal: bytes, expected_key: str) -> int | None:
    """The quote byte if ``literal`` is exactly ``"key"`` or ``'key'`` for ``expected_key``."""
    if len(literal) < 2 or literal[0] not in _QUOTES or literal[-1] != literal[0]:
        return None  # a prefix (r"", b""), or not a string at all
    inner = literal[1:-1]
    if literal[0] in inner or b"\\" in inner:
        return None  # implicit concatenation, or an escape
    try:
        if inner.decode("utf-8") != expected_key:
            return None  # the spans no longer point at the key the scan saw
    except UnicodeDecodeError:
        return None
    return literal[0]


def _before_after(source: bytes, read: FieldRead, new_literal: bytes) -> str:
    assert read.key_span is not None
    expr = source[read.expr_span.start : read.expr_span.end]
    if not (
        read.expr_span.start <= read.key_span.start and read.key_span.end <= read.expr_span.end
    ):
        return new_literal.decode("utf-8")
    offset = read.key_span.start - read.expr_span.start
    after = expr[:offset] + new_literal + expr[offset + read.key_span.end - read.key_span.start :]
    return f"{expr.decode('utf-8', 'replace')}  ->  {after.decode('utf-8', 'replace')}"
