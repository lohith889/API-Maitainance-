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
from driftpilot.fixers import auth_move, llm, pagination, rename_key, type_coerce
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
    "llm",
    "pagination",
    "rename_key",
    "run_fix",
    "type_coerce",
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
    llm_client_factory: Callable[[], Any] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> FixOutcome:
    """Fix what can be fixed, keep it only if it is proven, and say what is left.

    ``use_llm`` adds a second stage after the mechanical fixes: Claude drafts a replacement for
    each function that holds a finding no fixer could handle. Both stages face the same gates.
    A dry run never calls Claude.
    """
    by_id = {f.id: f for f in findings}
    actionable = [f for f in findings if f.severity in ("BREAKING", "RISKY")]
    planned, edits, remaining, notes = _plan(cfg, actionable, usage)
    outcome = FixOutcome(applied=[], remaining=remaining, notes=notes)
    planned_ids = [f.id for f in planned]
    allowed = list(cfg.code.paths)

    if dry_run:
        if use_llm:
            for finding_id in remaining:
                if by_id[finding_id].fix.strategy == "assisted":
                    notes[finding_id] = "a dry run does not call Claude"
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
        llm_ids = _draft_with_claude(cfg, findings, usage, bool(planned), outcome, backup,
                                     llm_client_factory)
        outcome.remaining = [i for i in outcome.remaining if i not in llm_ids]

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
) -> list[str]:
    """Ask Claude for the findings the fixers left, apply its proposals, return the fixed ids.

    The state is re-read first: after the mechanical edits the file bytes, and so every span,
    are new. ``backup`` is extended so that one restore undoes both stages.
    """
    current = usage_scanner.scan(cfg) if files_changed else usage
    assisted = [
        f
        for f in classify([f.change for f in findings], current, cfg)
        if f.severity != "SAFE" and f.fix.strategy == "assisted"
    ]
    if not assisted:
        return []
    attach_suggestions(assisted, current, cfg)
    factory = client_factory if client_factory is not None else llm.default_client_factory
    result = llm.fix_assisted(assisted, current, cfg, factory)
    outcome.notes.update(result.notes)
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
