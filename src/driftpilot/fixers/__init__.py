"""Applying fixes (CLAUDE.md section 4.11): plan, apply, re-check, verify, roll back.

``run_fix`` is all or nothing (S5):

1. every BREAKING/RISKY finding with an ``auto`` plan is turned into byte edits by its fixer;
   findings a fixer cannot handle, and edits that conflict with an earlier one, stay unfixed;
2. the edits are applied only if every file still hashes to what the scan saw, lies under
   ``code.paths`` and still parses;
3. a fresh scan must show every fixed finding as SAFE, or everything is rolled back;
4. the project's own tests (``verify.test_command``) must pass, or everything is rolled back.

Spans always come from a scan made in this process and are checked against the file hash; they
are never read back from a report or a file.

With ``--llm`` a second stage follows the mechanical fixes (opt-in, S8): see ``fixers.llm``.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from driftpilot import report
from driftpilot import usage as usage_scanner
from driftpilot.classify import Finding, classify
from driftpilot.config import DriftConfig
from driftpilot.fixers import auth_move, groq, llm, pagination, rename_key, type_coerce
from driftpilot.fixers.edit import (
    Edit,
    EditError,
    FixResult,
    apply_edits,
    check_overlaps,
    preview_edits,
    restore,
    unified_patch,
)
from driftpilot.usage import UsageIndex

__all__ = [
    "Edit",
    "EditError",
    "FixOutcome",
    "FixResult",
    "attach_suggestions",
    "auth_move",
    "groq",
    "llm",
    "pagination",
    "rename_key",
    "run_fix",
    "type_coerce",
    "write_fix_record",
]

# The fixers that rewrite code by themselves. ``pagination`` only explains, and ``llm`` (Claude)
# runs as a separate, opt-in stage of ``run_fix``.
_FIXERS = {
    "rename_key": rename_key,
    "type_coerce": type_coerce,
    "auth_move": auth_move,
}
_TAIL_LINES = 40


@dataclass
class FixOutcome:
    applied: list[str]  # finding ids fixed and kept
    remaining: list[str]  # finding ids not fixed
    notes: dict[str, str] = field(default_factory=dict)  # finding id -> reason / pointer
    rolled_back: bool = False
    verify_returncode: int | None = None
    patch: str = ""  # unified diff of what was applied (or attempted)
    verify_output: str = ""  # the tail of the verify command's output, when it failed
    llm_fixed: list[str] = field(default_factory=list)  # finding ids the model drafted a fix for
    attempts: int = 1  # how many times the whole fix ran (more than 1 only with --llm retries)
    drafts: dict[str, str] = field(default_factory=dict)  # "file::function" -> the model's draft
    rescan_output: str = ""  # which findings the re-scan still saw, when it rolled back


def write_fix_record(
    cfg: DriftConfig, findings: list[Finding], outcome: FixOutcome, *, generated_at: str
) -> Path:
    """Record what a (real) ``fix`` kept, in ``reports/last-fix.json``.

    A clean ``check`` after a good fix rewrites ``drift-report.json`` with nothing in it, so
    ``driftpilot pr`` needs this record to say what the commit is for. It holds the findings
    that were fixed, the notes (what the model said) and how many attempts it took; credentials
    are shown as ``***`` like in every report.
    """
    by_id = {f.id: f for f in findings}
    document = {
        "schema_version": 1,
        "generated_at": generated_at,
        "attempts": outcome.attempts,
        "rolled_back": outcome.rolled_back,
        "applied": [by_id[i].model_dump(mode="json") for i in outcome.applied if i in by_id],
        "remaining": list(outcome.remaining),
        "notes": dict(outcome.notes),
    }
    path = cfg.state_dir / "reports" / "last-fix.json"
    return report.write_document(path, document, secrets=cfg.secret_values())


def attach_suggestions(findings: list[Finding], usage: UsageIndex, cfg: DriftConfig) -> None:
    """Fill ``fix.suggestion`` with a snippet a person can act on."""
    for finding in findings:
        module = _suggester(finding)
        if module is None:
            continue
        finding.fix.suggestion = module.plan(finding, usage, cfg).suggestion


def _suggester(finding: Finding) -> Any:
    if finding.severity == "SAFE":
        return None
    kind, fixer = finding.change.kind, finding.fix.fixer
    if fixer == "pagination":
        return pagination
    if kind == "field_renamed":  # auto, or assisted: show what the rename would look like
        return rename_key
    if fixer in ("type_coerce", "auth_move"):
        return _FIXERS[fixer]
    return None


def run_fix(
    cfg: DriftConfig,
    findings: list[Finding],
    usage: UsageIndex,
    *,
    dry_run: bool = False,
    verify: bool = True,
    use_llm: bool = False,
    llm_only: bool = False,
    llm_attempts: int | None = None,
    llm_client_factory: Callable[[], Any] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> FixOutcome:
    """Fix what can be fixed, keep it only if it is proven, and say what is left.

    ``use_llm`` adds a second stage after the mechanical fixes: the model (Claude or Groq,
    ``llm.provider``) drafts a replacement for each function that holds a finding no fixer could
    handle. ``llm_only`` skips the mechanical fixers and gives *every* finding to the model.
    Both stages face the same gates. A dry run never calls the model.

    With the model in play, a fix that is rolled back (tests fail, the finding is not resolved,
    a proposal is rejected) is tried again, up to ``llm_attempts`` times (default
    ``llm.attempts``): the next request carries the reason and the failing tests' output. Every
    attempt starts from the original files, so what is kept is always proven.
    """
    use_llm = use_llm or llm_only
    limit = llm_attempts if llm_attempts is not None else cfg.llm.attempts
    attempts = max(1, limit) if use_llm and not dry_run else 1
    feedback: str | None = None
    previous: dict[str, str] = {}
    for attempt in range(1, attempts + 1):
        outcome = _run_fix_once(
            cfg,
            findings,
            usage,
            dry_run=dry_run,
            verify=verify,
            use_llm=use_llm,
            llm_only=llm_only,
            llm_client_factory=llm_client_factory,
            runner=runner,
            feedback=feedback,
            previous=previous,
        )
        outcome.attempts = attempt
        if attempt == attempts or not _worth_another_attempt(outcome):
            break
        feedback = _feedback_for_retry(outcome)
        previous = outcome.drafts
    return outcome


_FEEDBACK_MAX = 4000


def _worth_another_attempt(outcome: FixOutcome) -> bool:
    """True if nothing was kept and the model's own work is what failed."""
    if outcome.applied:
        return False
    if outcome.rolled_back and outcome.llm_fixed:
        return True
    return any(
        outcome.notes.get(finding_id, "").startswith("proposal rejected")
        for finding_id in outcome.remaining
    )


def _feedback_for_retry(outcome: FixOutcome) -> str:
    reasons: list[str] = []
    for finding_id in outcome.remaining:
        note = outcome.notes.get(finding_id, "")
        if note.startswith(("rolled back", "proposal rejected")) and note not in reasons:
            reasons.append(note)
    if outcome.rescan_output:
        reasons.append(outcome.rescan_output)
    if outcome.verify_output:
        reasons.append(f"Output of the project's tests (last lines):\n{outcome.verify_output}")
    return "\n".join(reasons)[:_FEEDBACK_MAX]


def _run_fix_once(
    cfg: DriftConfig,
    findings: list[Finding],
    usage: UsageIndex,
    *,
    dry_run: bool,
    verify: bool,
    use_llm: bool,
    llm_only: bool,
    llm_client_factory: Callable[[], Any] | None,
    runner: Callable[..., Any],
    feedback: str | None,
    previous: dict[str, str] | None = None,
) -> FixOutcome:
    """One pass: plan, apply, draft with the model, re-scan, verify, roll back on any failure."""
    by_id = {f.id: f for f in findings}
    actionable = [f for f in findings if f.severity in ("BREAKING", "RISKY")]
    if llm_only:
        planned: list[Finding] = []
        edits: list[Edit] = []
        remaining = [f.id for f in actionable]
        notes = {f.id: "left to the model (--llm-only)" for f in actionable}
    else:
        planned, edits, remaining, notes = _plan(cfg, actionable, usage)
    outcome = FixOutcome(applied=[], remaining=remaining, notes=notes)
    planned_ids = [f.id for f in planned]
    allowed = list(cfg.code.paths)

    if dry_run:
        if use_llm:
            for finding_id in remaining:
                if by_id[finding_id].fix.strategy == "assisted" or llm_only:
                    notes[finding_id] = "a dry run does not call the model"
        if not planned:
            _write_patch(cfg, "")
            return outcome
        try:
            backup = preview_edits(edits, usage.file_hashes, allowed_roots=allowed)
        except EditError as exc:
            return _failed(cfg, outcome, planned_ids, f"not applied: {exc}", rolled_back=False)
        outcome.patch = report.redact(unified_patch(backup, cfg.config_dir), cfg.secret_values())
        _write_patch(cfg, outcome.patch)
        outcome.applied = planned_ids
        return outcome

    if not planned and not use_llm:
        _write_patch(cfg, "")
        return outcome

    backup: dict[Path, tuple[bytes, bytes]] = {}
    if planned:
        try:
            backup = apply_edits(edits, usage.file_hashes, allowed_roots=allowed)
        except EditError as exc:
            return _failed(cfg, outcome, planned_ids, f"not applied: {exc}", rolled_back=False)

    llm_ids: list[str] = []
    if use_llm:
        llm_ids = _draft_with_claude(
            cfg, findings, usage, bool(planned), outcome, backup, llm_client_factory,
            llm_only=llm_only, feedback=feedback, previous=previous,
        )  # fmt: skip
        outcome.remaining = [i for i in outcome.remaining if i not in llm_ids]
        outcome.llm_fixed = list(llm_ids)

    outcome.patch = report.redact(unified_patch(backup, cfg.config_dir), cfg.secret_values())
    _write_patch(cfg, outcome.patch)
    fixed_ids = planned_ids + llm_ids
    if not fixed_ids:
        return outcome
    everything = fixed_ids + outcome.remaining

    # A fix only counts if a fresh scan agrees the finding is gone.
    after = classify([f.change for f in findings], usage_scanner.scan(cfg), cfg)
    severity = {f.id: f.severity for f in after}
    if [i for i in fixed_ids if severity.get(i) != "SAFE"]:
        restore(backup)
        outcome.rescan_output = _still_unsafe(cfg, [f for f in after if f.id in fixed_ids])
        reason = (
            "rolled back: the edit did not fix the finding (a fresh scan still rates it unsafe)"
        )
        return _failed(cfg, outcome, fixed_ids, reason, rolled_back=True, order=everything)

    reason = _run_verify(cfg, runner, outcome) if verify else None
    if reason is not None:
        restore(backup)
        return _failed(cfg, outcome, fixed_ids, reason, rolled_back=True, order=everything)

    outcome.applied = fixed_ids
    return outcome


def _draft_with_claude(
    cfg: DriftConfig,
    findings: list[Finding],
    usage: UsageIndex,
    files_changed: bool,
    outcome: FixOutcome,
    backup: dict[Path, tuple[bytes, bytes]],
    client_factory: Callable[[], Any] | None,
    *,
    llm_only: bool = False,
    feedback: str | None = None,
    previous: dict[str, str] | None = None,
) -> list[str]:
    """Ask the model for the findings the fixers left, apply its proposals, return the fixed ids.

    With ``llm_only`` that means every BREAKING/RISKY finding that has a fix plan, the
    auto-fixable ones included. The state is re-read first: after the mechanical edits the file
    bytes, and so every span, are new. ``backup`` is extended so that one restore undoes both
    stages.
    """
    current = usage_scanner.scan(cfg) if files_changed else usage
    strategies = ("assisted", "auto") if llm_only else ("assisted",)
    assisted = [
        f
        for f in classify([f.change for f in findings], current, cfg)
        if f.severity != "SAFE" and f.fix.strategy in strategies
    ]
    if not assisted:
        return []
    attach_suggestions(assisted, current, cfg)
    factory = client_factory if client_factory is not None else llm.factory_for(cfg)
    result = llm.fix_assisted(assisted, current, cfg, factory, feedback=feedback, previous=previous)
    outcome.notes.update(result.notes)
    outcome.drafts.update(result.drafts)
    if not result.edits:
        return []
    try:
        second = apply_edits(result.edits, current.file_hashes, allowed_roots=list(cfg.code.paths))
    except EditError as exc:
        for finding_id in result.fixed:
            outcome.notes[finding_id] = f"not applied: {exc}"
        return []
    for path, (old, new) in second.items():
        backup[path] = (backup[path][0] if path in backup else old, new)
    return result.fixed


def _still_unsafe(cfg: DriftConfig, after: list[Finding]) -> str:
    """Say which findings the fresh scan still rates unsafe, and where the code still reads them."""
    lines: list[str] = []
    for finding in after:
        if finding.severity == "SAFE":
            continue
        change = finding.change
        where = ", ".join(sorted({f"{u.file}:{u.line}" for u in finding.usages})[:6])
        target = change.path or change.kind
        lines.append(
            f"- {change.kind} {target} is still {finding.severity}: "
            f"{finding.fix.description} Still used at: {where or 'no place found'}."
        )
    if not lines:
        return ""
    text = "The code was re-scanned after your edits, and these findings still apply:\n"
    return report.redact(text + "\n".join(lines), cfg.secret_values())


def _run_verify(cfg: DriftConfig, runner: Callable[..., Any], outcome: FixOutcome) -> str | None:
    """Run the project's tests. Returns why everything must be rolled back, or None if they pass."""
    command = cfg.resolved_test_command()
    if command is None:
        return None
    try:
        result = runner(
            command,
            shell=True,
            cwd=cfg.config_dir,
            timeout=cfg.verify.timeout_s,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return f"rolled back: the verify command timed out after {cfg.verify.timeout_s:g}s"
    except OSError as exc:
        return f"rolled back: the verify command could not run ({exc})"
    outcome.verify_returncode = result.returncode
    if result.returncode == 0:
        return None
    output = f"{result.stdout or ''}{result.stderr or ''}"
    lines = report.redact(output, cfg.secret_values()).splitlines()
    outcome.verify_output = "\n".join(lines[-_TAIL_LINES:])
    return f"rolled back: the verify command failed (exit {result.returncode})"


def _plan(
    cfg: DriftConfig, actionable: list[Finding], usage: UsageIndex
) -> tuple[list[Finding], list[Edit], list[str], dict[str, str]]:
    """Edits for every auto finding that has them; the rest go to ``remaining`` with a note."""
    planned: list[Finding] = []
    edits: list[Edit] = []
    remaining: list[str] = []
    notes: dict[str, str] = {}
    for finding in actionable:
        fixer = finding.fix.fixer
        if finding.fix.strategy != "auto" or fixer not in _FIXERS:
            remaining.append(finding.id)
            notes[finding.id] = _manual_note(finding)
            continue
        result = _FIXERS[fixer].plan(finding, usage, cfg)
        if result.skipped_reason or not result.edits:
            remaining.append(finding.id)
            notes[finding.id] = f"not fixed: {result.skipped_reason or 'no edits'}"
            continue
        try:
            check_overlaps([*edits, *result.edits])
        except EditError as exc:
            remaining.append(finding.id)
            notes[finding.id] = f"not fixed: conflicts with another fix ({exc})"
            continue
        planned.append(finding)
        edits.extend(result.edits)
    return planned, edits, remaining, notes


def _manual_note(finding: Finding) -> str:
    if finding.fix.strategy == "assisted":
        if finding.fix.suggestion:
            return "needs a person: see the suggestion (or run fix --llm for a draft)"
        return "needs a person (run fix --llm for a draft)"
    return "no automatic fix exists for this change"


def _failed(
    cfg: DriftConfig,
    outcome: FixOutcome,
    planned_ids: list[str],
    reason: str,
    *,
    rolled_back: bool,
    order: list[str] | None = None,
) -> FixOutcome:
    """Nothing is kept: the planned findings join the unfixed ones, each with the reason."""
    for finding_id in planned_ids:
        outcome.notes[finding_id] = reason
    outcome.applied = []
    outcome.rolled_back = rolled_back
    outcome.remaining = order if order is not None else planned_ids + outcome.remaining
    if not rolled_back:
        _write_patch(cfg, "")
    return outcome


def _write_patch(
    cfg: DriftConfig, patch: str, secrets: set[str] | frozenset[str] = frozenset()
) -> None:
    """Write ``reports/fix.patch``. A credential written in the code is shown as ``***``."""
    path = cfg.state_dir / "reports" / "fix.patch"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(report.redact(patch, secrets).encode("utf-8"))
