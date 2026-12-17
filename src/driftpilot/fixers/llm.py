"""Claude-assisted fixes for the findings no mechanical fixer can handle (CLAUDE.md Phase 9).

Opt-in only (S8): nothing here runs, and no client is created, unless ``fix --llm`` asked for it.

For every function that holds an assisted finding, Claude receives *that function's source* and a
description of what changed in the API (paths and types, never values), and returns a complete
replacement for the function. The proposal is checked before it is used: same name, same
parameters, one function and nothing else, no decorators, no new imports, and valid Python. The
caller (``run_fix``) then applies the same gates as for any fix: a fresh scan must show the finding
resolved, the project's tests must pass, and otherwise every file is rolled back.

Everything sent is passed through ``report.redact`` with the configured credentials (S1).
"""

from __future__ import annotations

import ast
import json
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from driftpilot import report
from driftpilot.classify import Finding, relative_path
from driftpilot.config import DriftConfig
from driftpilot.contract import Contract, ContractStore
from driftpilot.fixers.edit import Edit, read_scanned
from driftpilot.usage import UsageIndex, line_starts

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_CONTRACT_LINES = 150
MAX_EXPLANATION = 300


class FixProposal(BaseModel):
    """What Claude returns for one function."""

    function_name: str
    new_source: str
    explanation: str


class LLMUnavailable(Exception):
    """Claude cannot be used: the package or credentials are missing. The message says why."""


@dataclass
class LLMResult:
    edits: list[Edit] = field(default_factory=list)
    fixed: list[str] = field(default_factory=list)  # findings every one of whose functions changed
    notes: dict[str, str] = field(default_factory=dict)  # finding id -> why not / what Claude said
    # "file::function" -> the replacement source the model proposed and the checks accepted. A
    # retry shows it back to the model next to the reason it was rolled back.
    drafts: dict[str, str] = field(default_factory=dict)


def default_client_factory() -> Any:
    """``anthropic.Anthropic()``: credentials come from ``ant auth login`` or ANTHROPIC_API_KEY.

    The package is imported here, not at module level: it is an optional extra.
    """
    try:
        import anthropic
    except ImportError:
        raise LLMUnavailable(
            "the anthropic package is not installed (pip install 'driftpilot[llm]')"
        ) from None
    return anthropic.Anthropic()


def factory_for(cfg: DriftConfig) -> Callable[[], Any]:
    """The client factory for ``llm.provider`` (Claude's is looked up at call time)."""
    if cfg.llm.provider == "groq":
        from driftpilot.fixers import groq

        return groq.groq_client_factory
    return default_client_factory


def who(cfg: DriftConfig) -> str:
    """What notes call the model: "Claude", or the Groq model's own name."""
    return "Claude" if cfg.llm.provider == "anthropic" else cfg.llm.model


# --------------------------------------------------------------------------- entry point


def fix_assisted(
    findings: list[Finding],
    usage: UsageIndex,
    cfg: DriftConfig,
    client_factory: Callable[[], Any],
    *,
    feedback: str | None = None,
    previous: dict[str, str] | None = None,
) -> LLMResult:
    """Ask the model for a replacement of each function that holds one of the ``findings``.

    ``feedback`` is what went wrong with an earlier attempt (a rolled-back edit, the failing
    tests' output, a rejected proposal); it is added to every request. ``previous`` holds that
    attempt's drafts (``LLMResult.drafts``): each function's request shows the draft that failed.
    """
    result = LLMResult()
    groups, problems = _group(findings, usage, cfg)
    for finding_id, problem in problems.items():
        result.notes[finding_id] = problem

    client: Any = None
    unavailable: str | None = None
    proposals: dict[tuple, _Accepted] = {}
    observed = ContractStore(cfg.state_dir)
    for key in sorted(groups, key=lambda k: (k[0].as_posix(), k[1])):
        group = groups[key]
        if unavailable is not None:
            _note_all(result, group, f"LLM unavailable: {unavailable}")
            continue
        try:
            client = client if client is not None else client_factory()
        except Exception as exc:
            unavailable = _why_unavailable(exc)
            _note_all(result, group, f"LLM unavailable: {unavailable}")
            continue
        earlier = (previous or {}).get(_draft_key(group, cfg))
        outcome = _ask(client, group, cfg, observed, feedback, earlier)
        if isinstance(outcome, _Unavailable):
            unavailable = outcome.reason
            _note_all(result, group, f"LLM unavailable: {unavailable}")
        elif isinstance(outcome, str):
            _note_all(result, group, outcome)
        else:
            proposals[key] = outcome
            result.drafts[_draft_key(group, cfg)] = outcome.source

    # A finding counts as fixed only if every function it touches was rewritten.
    needed: dict[str, set[tuple]] = {}
    for key, group in groups.items():
        for finding in group.findings:
            needed.setdefault(finding.id, set()).add(key)
    for finding in findings:
        keys = needed.get(finding.id, set())
        if finding.id in problems or not keys:
            continue
        if keys <= proposals.keys():
            result.fixed.append(finding.id)
            explanations = "; ".join(sorted({proposals[k].explanation for k in keys}))
            result.notes[finding.id] = f"fixed by {who(cfg)}: {explanations}"
        else:
            result.notes.setdefault(
                finding.id, "not fixed: Claude's proposal for a function was rejected"
            )
    used = {key for finding_id in result.fixed for key in needed[finding_id]}
    result.edits = [
        proposals[key].edit for key in sorted(used, key=lambda k: (k[0].as_posix(), k[1]))
    ]
    return result


# --------------------------------------------------------------------------- grouping


@dataclass
class _Group:
    file: Path
    start: int
    end: int
    name: str
    is_async: bool
    node: ast.FunctionDef | ast.AsyncFunctionDef
    source: bytes  # the whole file as scanned
    first_line: int
    last_line: int
    prefix: bytes  # the whitespace before `def`
    findings: list[Finding] = field(default_factory=list)


@dataclass
class _Accepted:
    edit: Edit
    explanation: str
    source: str = ""  # the replacement text, as it goes into the file


def _draft_key(group: _Group, cfg: DriftConfig) -> str:
    return f"{relative_path(group.file, cfg.config_dir)}::{group.name}"


@dataclass
class _Unavailable:
    reason: str


def _group(
    findings: list[Finding], usage: UsageIndex, cfg: DriftConfig
) -> tuple[dict[tuple, _Group], dict[str, str]]:
    """The functions to rewrite, each with its findings, and findings that cannot be placed."""
    groups: dict[tuple, _Group] = {}
    problems: dict[str, str] = {}
    files: dict[Path, tuple[bytes, ast.Module, list[int]] | None] = {}
    for finding in findings:
        seen: set[tuple] = set()
        if not finding.usages:
            problems[finding.id] = "not fixed: no place in your code to rewrite"
            continue
        for ref in finding.usages:
            path = Path(ref.file)
            path = (path if path.is_absolute() else cfg.config_dir / path).resolve()
            if path not in files:
                files[path] = _load(path, usage)
            loaded = files[path]
            where = f"{relative_path(path, cfg.config_dir)}:{ref.line}"
            if loaded is None:
                problems[finding.id] = f"not fixed: {where}: the file changed since the scan"
                break
            source, tree, starts = loaded
            node = _innermost_function(tree, ref.line)
            if node is None:
                problems[finding.id] = f"not fixed: {where} is outside any function"
                break
            start = starts[node.lineno - 1] + node.col_offset
            end = _through_trailing_comment(
                source,
                starts[node.end_lineno - 1] + node.end_col_offset,  # type: ignore[operator]
            )
            prefix = source[starts[node.lineno - 1] : start]
            if prefix.strip():
                problems[finding.id] = f"not fixed: {where}: the function does not start its line"
                break
            key = (path, start, end)
            if key not in groups:
                groups[key] = _Group(
                    file=path,
                    start=start,
                    end=end,
                    name=node.name,
                    is_async=isinstance(node, ast.AsyncFunctionDef),
                    node=node,
                    source=source,
                    first_line=node.lineno,
                    last_line=node.end_lineno or node.lineno,
                    prefix=prefix,
                )
            if key not in seen:
                groups[key].findings.append(finding)
                seen.add(key)
    # A finding that could not be placed anywhere is not sent to Claude at all.
    for key in list(groups):
        groups[key].findings = [f for f in groups[key].findings if f.id not in problems]
        if not groups[key].findings:
            del groups[key]
    return groups, problems


def _through_trailing_comment(source: bytes, end: int) -> int:
    """Extend ``end`` over a ``# comment`` that follows the function's last statement.

    The comment is not part of the AST node. If it stayed outside the replaced range, a proposal
    that keeps the comment (as asked) would leave it twice.
    """
    stops = [i for i in (source.find(b"\n", end), source.find(b"\r", end)) if i != -1]
    line_end = min(stops) if stops else len(source)
    rest = source[end:line_end]
    return line_end if (not rest.strip() or rest.lstrip().startswith(b"#")) else end


def _load(path: Path, usage: UsageIndex) -> tuple[bytes, ast.Module, list[int]] | None:
    source = read_scanned(path, usage.file_hashes)
    if source is None:
        return None
    try:
        return source, ast.parse(source), line_starts(source)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _innermost_function(
    tree: ast.Module, line: int
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    best: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= line <= (node.end_lineno or node.lineno):
                if best is None or node.lineno >= best.lineno:
                    best = node
    return best


def _note_all(result: LLMResult, group: _Group, note: str) -> None:
    for finding in group.findings:
        result.notes[finding.id] = note


# --------------------------------------------------------------------------- the request


def _ask(
    client: Any,
    group: _Group,
    cfg: DriftConfig,
    store: ContractStore,
    feedback: str | None = None,
    previous_source: str | None = None,
) -> _Accepted | _Unavailable | str:
    """One request. Returns an accepted proposal, or a note saying why there is none."""
    prompt = _prompt(group, cfg, store, feedback, previous_source)
    prompt = report.redact(prompt, cfg.secret_values())
    try:
        response = client.beta.messages.parse(
            model=cfg.llm.model,
            max_tokens=cfg.llm.max_tokens,
            betas=[FALLBACK_BETA],
            fallbacks="default",  # server-side refusal fallback
            messages=[{"role": "user", "content": prompt}],
            output_format=FixProposal,
        )
    except Exception as exc:
        reason = _unavailable_reason(exc)
        if reason is not None:
            return _Unavailable(reason)
        text = report.redact(str(exc), cfg.secret_values())[:200]
        return f"LLM request failed: {type(exc).__name__}" + (f" ({text})" if text else "")

    if getattr(response, "stop_reason", None) == "refusal":  # before reading parsed_output
        details = getattr(response, "stop_details", None)
        category = getattr(details, "category", None)
        return f"{who(cfg)} declined to propose a fix" + (f" ({category})" if category else "")
    proposal = getattr(response, "parsed_output", None)
    if proposal is None:
        if getattr(response, "stop_reason", None) == "max_tokens":
            return f"{who(cfg)}'s answer was cut off (max_tokens); raise llm.max_tokens"
        return f"{who(cfg)} returned no proposal"
    if not isinstance(proposal, FixProposal):
        return f"{who(cfg)} returned an answer in an unexpected shape"

    replacement, problem = _validate(proposal, group)
    if replacement is None:
        return f"proposal rejected: {problem}"
    explanation = " ".join(proposal.explanation.split())[:MAX_EXPLANATION]
    edit = Edit(group.file, group.start, group.end, replacement)
    return _Accepted(
        edit,
        report.redact(explanation, cfg.secret_values()) or "no explanation",
        replacement.decode("utf-8", "replace"),
    )


def _unavailable_reason(exc: BaseException) -> str | None:
    """A reason if ``exc`` means Claude cannot be used at all (so asking again is pointless)."""
    name = type(exc).__name__
    message = str(exc).lower()
    if isinstance(exc, LLMUnavailable):
        return str(exc)
    if type(exc).__module__.endswith("fixers.groq") and name == "AuthenticationError":
        return str(exc)  # already says what to check
    if name in ("AuthenticationError", "PermissionDeniedError") or (
        isinstance(exc, TypeError) and "authentication" in message
    ):
        return "no usable Anthropic credentials (run `ant auth login`, or set ANTHROPIC_API_KEY)"
    return None


def _why_unavailable(exc: BaseException) -> str:
    reason = _unavailable_reason(exc)
    if reason is not None:
        return reason
    if isinstance(exc, ImportError):
        return "the anthropic package is not installed (pip install 'driftpilot[llm]')"
    return f"cannot create the Claude client ({type(exc).__name__})"


# --------------------------------------------------------------------------- the prompt


def _prompt(
    group: _Group,
    cfg: DriftConfig,
    store: ContractStore,
    feedback: str | None = None,
    previous_source: str | None = None,
) -> str:
    where = (
        f"{relative_path(group.file, cfg.config_dir)}, lines {group.first_line}-{group.last_line}"
    )
    function = group.source[group.start : group.end].decode("utf-8", "replace")
    function = group.prefix.decode("utf-8", "replace") + function
    lines = [
        "A third-party HTTP API that this Python code calls has changed how it behaves.",
        "Rewrite ONE function of the code so that it works with the API as it behaves now.",
        "",
        "## What changed in the API",
        "(found by comparing the API's earlier behavior with its current behavior)",
    ]
    for finding in group.findings:
        lines += _describe(finding)
    lines += ["", "## How the API answers now", "(field paths and their types; no values)"]
    lines += _contract_lines(group, store)
    lines += [
        "",
        f"## The function to rewrite ({where})",
        "```python",
        textwrap.dedent(function).rstrip(),
        "```",
    ]
    if feedback:
        lines += [
            "",
            "## Your previous attempt did not work",
            "Everything was rolled back, so the function above is the original. What went wrong:",
            "```",
            feedback.strip(),
            "```",
        ]
        if previous_source:
            lines += [
                "This is the version of this function you proposed, which caused it:",
                "```python",
                previous_source.strip("\n"),
                "```",
            ]
        lines.append("Read the failure carefully, find its cause, and do not repeat the mistake.")
    lines += [
        "",
        "## Rules",
        "- Return the complete replacement function with the same name and the same parameters"
        " (same `def`/`async def`).",
        "- Make the minimal change that handles what changed. Keep everything else as it is:"
        " names, comments, structure, style.",
        "- Preserve output units. If a measurement now includes a unit field, use it to"
        " convert the value to the original units before aggregation.",
        "- Add no new imports. Use only names the function and its module already use.",
        "- Return only the function: no decorators, no other functions, no code outside it.",
        "- If the change cannot be handled inside this function, return the function unchanged"
        " and say why in `explanation`.",
        "- Put a one or two sentence summary of what you changed in `explanation`.",
    ]
    return "\n".join(lines)


def _describe(finding: Finding) -> list[str]:
    change = finding.change
    lines = [
        "",
        f"- kind: {change.kind}",
        f"  endpoint: {change.api}.{change.endpoint_id}",
    ]
    if change.path:
        lines.append(f"  path: {change.path}")
    if change.new_path:
        lines.append(f"  renamed to: {change.new_path} (confidence {change.confidence:.2f})")
    if change.old is not None:
        lines.append(f"  was: {json.dumps(change.old, sort_keys=True)}")
    if change.new is not None:
        lines.append(f"  now: {json.dumps(change.new, sort_keys=True)}")
    if change.details:
        lines.append(f"  details: {json.dumps(change.details, sort_keys=True)}")
    if finding.fix.suggestion:
        lines.append("  a sketch from the analysis:")
        lines += [f"    {line}" for line in finding.fix.suggestion.splitlines()]
    return lines


def _contract_lines(group: _Group, store: ContractStore) -> list[str]:
    endpoints = sorted({(f.change.api, f.change.endpoint_id) for f in group.findings})
    lines: list[str] = []
    for api, endpoint in endpoints:
        contract = _observed(store, api, endpoint)
        if contract is None or not contract.shape.paths:
            continue
        lines.append(f"{api}.{endpoint}:")
        entries = sorted(contract.shape.paths.items())
        for path, info in entries[:MAX_CONTRACT_LINES]:
            lines.append(f"  {path}: {'|'.join(sorted(info.types))}")
        if len(entries) > MAX_CONTRACT_LINES:
            lines.append(f"  ... and {len(entries) - MAX_CONTRACT_LINES} more paths")
    return lines or ["(not available)"]


def _observed(store: ContractStore, api: str, endpoint: str) -> Contract | None:
    try:
        return store.load("observed", api, endpoint)
    except Exception:
        return None


# --------------------------------------------------------------------------- validating


def _validate(proposal: FixProposal, group: _Group) -> tuple[bytes | None, str]:
    """The bytes that replace the function, or (None, why the proposal cannot be used)."""
    if proposal.function_name != group.name:
        return None, (
            f"Claude named the function {proposal.function_name!r}, expected {group.name!r}"
        )
    text = textwrap.dedent(proposal.new_source.replace("\r\n", "\n")).strip("\n")
    if not text.strip():
        return None, "the proposal contains no function"
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return None, f"the code does not parse ({exc.msg}, line {exc.lineno})"
    functions = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    if len(tree.body) != 1 or len(functions) != 1:
        return None, "it must define exactly one top-level function and nothing else"
    function = functions[0]
    if function.name != group.name:
        return None, f"the function is called {function.name!r}, expected {group.name!r}"
    if function.decorator_list:
        return None, "it carries decorators; the original's are kept, so give only the function"
    if isinstance(function, ast.AsyncFunctionDef) != group.is_async:
        return None, "it changes between `def` and `async def`"
    if _signature(function) != _signature(group.node):
        return None, "it changes the function's signature"
    if _imports(function) > _imports(group.node):
        return None, "it adds an import"

    eol = b"\r\n" if b"\r\n" in group.source else b"\n"
    lines = text.split("\n")
    body = [lines[0].encode("utf-8")]
    for line in lines[1:]:
        encoded = line.encode("utf-8")
        body.append(group.prefix + encoded if line.strip() else encoded)
    return eol.join(body), ""


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple:
    a = node.args
    return (
        tuple(x.arg for x in a.posonlyargs),
        tuple(x.arg for x in a.args),
        a.vararg.arg if a.vararg else None,
        tuple(x.arg for x in a.kwonlyargs),
        a.kwarg.arg if a.kwarg else None,
        len(a.defaults),
        sum(d is not None for d in a.kw_defaults),
    )


def _imports(node: ast.AST) -> int:
    return sum(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(node))
