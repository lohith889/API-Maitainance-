"""The ``driftpilot`` command line (CLAUDE.md section 4.13).

Commands: ``snapshot``, ``scan``, ``check``, ``fix``, ``accept`` and ``pr``. ``fix --llm``
adds model-assisted fixes (opt-in); ``fix --llm-only`` lets the model fix everything.

Exit codes: 0 ok, 1 findings or endpoint failures, 2 tool or config errors.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict
from enum import Enum
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from driftpilot import onboarding, probe, report
from driftpilot import usage as usage_scanner
from driftpilot.agent.commands import app as agent_app
from driftpilot.classify import Finding, sort_findings
from driftpilot.config import ApiConfig, ConfigError, DriftConfig, EndpointConfig, load_config
from driftpilot.contract import (
    AuthObservation,
    Contract,
    ContractError,
    ContractStore,
    PaginationInfo,
    utc_timestamp,
)
from driftpilot.engine import analyze
from driftpilot.fixers import FixOutcome, attach_suggestions, run_fix, write_fix_record
from driftpilot.pr import PrError, create_pr
from driftpilot.watch import runtime_findings

app = typer.Typer(
    name="driftpilot",
    help=(
        "DriftPilot: find third-party API changes that break your code, "
        "and patch the simple ones automatically."
    ),
    no_args_is_help=True,
    add_completion=False,
)

app.add_typer(agent_app, name="agent")

console = Console()
err_console = Console(stderr=True)

STATE_GITIGNORE = (
    "# Written by DriftPilot. Commit baseline/ and history/; these are local.\n"
    "observed/\n"
    "reports/\n"
    "usage.json\n"
    "events.jsonl\n"
)


class FailOn(str, Enum):
    breaking = "breaking"
    risky = "risky"
    never = "never"


# Accepted before the command (`driftpilot -c x.yaml check`) and after it (`check -c x.yaml`);
# a value given after the command wins. Resolved by `_config_path`.
ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="Path to driftpilot.yaml (default: ./driftpilot.yaml)."),
]
ApiOption = Annotated[str | None, typer.Option("--api", help="Only this API.")]
EndpointOption = Annotated[str | None, typer.Option("--endpoint", help="Only this endpoint id.")]

DEFAULT_CONFIG = Path("driftpilot.yaml")


@app.callback()
def _main(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to driftpilot.yaml (default ./driftpilot.yaml)."),
    ] = None,
) -> None:
    ctx.obj = {"config": config}
    _make_output_streams_safe()
    _install_log_handler()


def _config_path(ctx: typer.Context, config: Path | None) -> Path:
    """The command's own ``--config``, else the one given before the command, else the default."""
    if config is not None:
        return config
    given = ctx.obj.get("config") if isinstance(ctx.obj, dict) else None
    return given if given is not None else DEFAULT_CONFIG


# --------------------------------------------------------------------------- helpers


def _make_output_streams_safe() -> None:
    """Never crash on characters the output encoding lacks (e.g. on a Windows pipe)."""
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("_", "-")
        if encoding in ("utf-8", "utf8"):
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(errors="replace")


class _ConsoleLogHandler(logging.Handler):
    """Prints DriftPilot's own warnings as ``warning: ...`` lines on stderr."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:
            return
        err_console.print(f"[yellow]warning:[/] {escape(_safe_text(message))}", soft_wrap=True)


def _install_log_handler() -> None:
    library_logger = logging.getLogger("driftpilot")
    if not any(isinstance(h, _ConsoleLogHandler) for h in library_logger.handlers):
        library_logger.addHandler(_ConsoleLogHandler(level=logging.WARNING))


def _safe_text(text: str) -> str:
    """Swap the arrow used in auth attempts for ASCII when the output can't encode it."""
    if console.encoding.lower().startswith("utf"):
        return text
    return text.replace("\u2192", "->")


def _error(message: str) -> None:
    err_console.print(f"[bold red]error:[/] {escape(message)}", soft_wrap=True)


def _warn(message: str) -> None:
    err_console.print(f"[yellow]warning:[/] {escape(_safe_text(message))}", soft_wrap=True)


@contextlib.contextmanager
def _exit_2_on_errors() -> Iterator[None]:
    """Config, contract and pull request errors print a readable message and exit 2."""
    try:
        yield
    except (ConfigError, ContractError, PrError) as exc:
        _error(str(exc))
        raise typer.Exit(code=2) from None


def _not_implemented(phase: int) -> NoReturn:
    console.print(f"not implemented yet (phase {phase})")
    raise typer.Exit(code=2)


def _display_path(path: Path) -> str:
    """``path`` relative to the working directory when it is inside it."""
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)


def _auth_text(auth: AuthObservation) -> str:
    if auth.placement == "none":
        return "none"
    scheme = f" ({auth.scheme})" if auth.scheme else ""
    return f"{auth.placement} {auth.name}{scheme}"


def _configured_auth_text(api: ApiConfig) -> str:
    if api.auth.value is None:
        return "none"
    scheme = f" ({api.auth.scheme})" if api.auth.placement == "header" and api.auth.scheme else ""
    return f"{api.auth.placement} {api.auth.name}{scheme}"


def _pagination_text(pagination: PaginationInfo) -> str:
    details = [part for part in (pagination.request_param, pagination.response_field) if part]
    return f"{pagination.style} ({', '.join(details)})" if details else pagination.style


def _ensure_state_gitignore(state_dir: Path) -> None:
    path = state_dir / ".gitignore"
    if not path.exists():
        state_dir.mkdir(parents=True, exist_ok=True)
        path.write_bytes(STATE_GITIGNORE.encode("utf-8"))


# --------------------------------------------------------------------------- commands


@app.command()
def snapshot(
    ctx: typer.Context,
    config: ConfigOption = None,
    api: ApiOption = None,
    endpoint: EndpointOption = None,
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite existing baseline contracts.")
    ] = False,
) -> None:
    """Probe the configured endpoints and record baseline contracts."""
    with _exit_2_on_errors():
        cfg = load_config(_config_path(ctx, config))
        store = ContractStore(cfg.state_dir)

        probed: list[tuple[str, EndpointConfig]] = []
        webhooks: list[tuple[str, EndpointConfig]] = []
        skipped: list[tuple[str, str, str]] = []
        for api_name, _api, ep in probe.select_endpoints(cfg, api, endpoint):
            if ep.kind == "webhook":
                webhooks.append((api_name, ep))
            elif (reason := probe.skip_reason(ep, cfg.probe)) is not None:
                skipped.append((api_name, ep.id, reason))
            else:
                probed.append((api_name, ep))

        existing = [
            path
            for path in (store.path_for("baseline", a, ep.id) for a, ep in probed + webhooks)
            if path.exists()
        ]
        if existing and not force:
            for path in existing:
                _error(f"a baseline already exists: {_display_path(path)}")
            _error("refusing to overwrite it; run again with --force to replace it")
            raise typer.Exit(code=2)

        # Webhooks first: reading sample files needs no network and fails fast.
        contracts: dict[tuple[str, str], tuple[Contract, probe.ProbeResult | None]] = {}
        for api_name, ep in webhooks:
            contracts[api_name, ep.id] = (probe.snapshot_webhook(api_name, ep, cfg.probe), None)
        if probed:
            for result in probe.probe_all(cfg, only_api=api, only_endpoint=endpoint):
                key = (result.contract.api, result.contract.endpoint_id)
                contracts[key] = (result.contract, result)

        _ensure_state_gitignore(cfg.state_dir)
        saved: list[Path] = []
        failed: list[tuple[Contract, probe.ProbeResult | None]] = []
        for contract, result in contracts.values():
            if contract.error is None:
                saved.append(store.save("baseline", contract))
            else:
                failed.append((contract, result))

    _print_snapshot(cfg, contracts, skipped, saved, failed)
    raise typer.Exit(code=1 if failed else 0)


def _print_snapshot(
    cfg,
    contracts: dict[tuple[str, str], tuple[Contract, probe.ProbeResult | None]],
    skipped: list[tuple[str, str, str]],
    saved: list[Path],
    failed: list[tuple[Contract, probe.ProbeResult | None]],
) -> None:
    """One line per endpoint, then notes and a summary. Lines are never wrapped."""
    if not contracts:
        console.print("[yellow]nothing to snapshot[/]: no endpoint was selected for probing")
    for contract, result in contracts.values():
        name = escape(f"{contract.api}.{contract.endpoint_id}")
        if contract.error is not None:
            status = "no response" if contract.status is None else f"HTTP {contract.status}"
            attempts = f"; auth attempts: {', '.join(result.auth_attempts)}" if result else ""
            console.print(
                f"[bold red]FAILED[/] {name}: {contract.error} ({status})"
                f"{escape(_safe_text(attempts))}; no baseline written",
                soft_wrap=True,
            )
            continue
        if result is None:
            details = f"webhook, {contract.sample_count} sample file(s)"
        else:
            details = (
                f"HTTP {contract.status}, {contract.sample_count} page(s), "
                f"auth {_auth_text(contract.auth)}, "
                f"pagination {_pagination_text(contract.pagination)}"
            )
        console.print(f"[green]saved[/]  {name}: {escape(details)}", soft_wrap=True)
        if result is not None and len(result.auth_attempts) > 1:
            configured = _configured_auth_text(cfg.apis[contract.api])
            console.print(
                f"[yellow]note:[/] {name}: the configured auth ({escape(configured)}) was "
                f"rejected; {escape(_auth_text(contract.auth))} worked. "
                f"Update apis.{escape(contract.api)}.auth in the config.",
                soft_wrap=True,
            )
    for api_name, endpoint_id, reason in skipped:
        console.print(
            f"[dim]skipped {escape(api_name)}.{escape(endpoint_id)}: {escape(reason)}[/]",
            soft_wrap=True,
        )

    summary = f"{len(saved)} baseline(s) written"
    if saved:
        summary += f" to {escape(_display_path(saved[0].parent.parent))}"
    if failed:
        summary += f", [red]{len(failed)} failed[/]"
    if skipped:
        summary += f", {len(skipped)} skipped"
    console.print(summary, soft_wrap=True)


@app.command()
def scan(
    ctx: typer.Context,
    config: ConfigOption = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Also print usage.json to stdout.")
    ] = False,
) -> None:
    """Scan the Python code for API call sites and the response fields it reads."""
    with _exit_2_on_errors():
        cfg = load_config(_config_path(ctx, config))
        index = usage_scanner.scan(cfg)
        _ensure_state_gitignore(cfg.state_dir)
        usage_path = cfg.state_dir / "usage.json"
        document = report.write_usage_json(
            index, usage_path, root=cfg.config_dir, secrets=cfg.secret_values()
        )

    for warning in index.warnings:
        _warn(warning)
    # With --json, stdout carries only the JSON document; the table moves to stderr.
    _print_scan_table(cfg, index, err_console if json_output else console)
    if json_output:
        sys.stdout.write(json.dumps(document, sort_keys=True, indent=2) + "\n")
    else:
        console.print(f"Usage written to {escape(_display_path(usage_path))}", soft_wrap=True)


def _print_scan_table(cfg: DriftConfig, index: usage_scanner.UsageIndex, out: Console) -> None:
    table = Table(title="Usage of each endpoint", title_justify="left")
    table.add_column("Endpoint", no_wrap=True)
    for heading in ("Calls", "Reads", "Unresolved", "Auth", "Paging"):
        table.add_column(heading, justify="right")
    calls = Counter((s.api, s.endpoint_id) for s in index.call_sites)
    paging = Counter((s.api, s.endpoint_id) for s in index.pagination_sites)
    auth = Counter(s.api for s in index.auth_sites)
    for api_name, api in cfg.apis.items():
        for position, ep in enumerate(api.endpoints):
            key = (api_name, ep.id)
            reads = index.reads_for(api_name, ep.id)
            table.add_row(
                Text(f"{api_name}.{ep.id}" + (" (webhook)" if ep.kind == "webhook" else "")),
                str(calls[key]),
                str(sum(1 for r in reads if r.path is not None)),
                str(sum(1 for r in reads if r.path is None)),
                # auth sites belong to an API, not an endpoint: shown on the API's first row
                str(auth[api_name]) if position == 0 else "",
                str(paging[key]),
            )
    out.print(table)
    out.print(
        f"{len(index.file_hashes)} file(s) scanned, {len(index.call_sites)} call site(s), "
        f"{len(index.reads)} read(s)",
        soft_wrap=True,
    )


@app.command()
def check(
    ctx: typer.Context,
    config: ConfigOption = None,
    fail_on: Annotated[
        FailOn,
        typer.Option(
            "--fail-on",
            case_sensitive=False,
            help="Exit 1 when a finding is at or above this severity.",
        ),
    ] = FailOn.breaking,
    offline: Annotated[
        bool, typer.Option("--offline", help="Reuse the last observed contracts; no probing.")
    ] = False,
    events: Annotated[
        Path | None,
        typer.Option("--events", help="Merge runtime drift events from this events.jsonl file."),
    ] = None,
) -> None:
    """Probe, diff against the baselines, and rate each change for this codebase."""
    with _exit_2_on_errors():
        cfg = load_config(_config_path(ctx, config))
        store = ContractStore(cfg.state_dir)
        _ensure_state_gitignore(cfg.state_dir)

        observed = _observe(cfg, store, offline)
        baselines = {(c.api, c.endpoint_id): c for c in store.all("baseline")}
        analysis = analyze(cfg, baselines, observed)
        comparison = analysis.comparison
        for key in comparison.missing_observations:
            _warn(f"{key[0]}.{key[1]}: no observed contract to compare with its baseline")
        for key in comparison.missing_baselines:
            _warn(f"{key[0]}.{key[1]} has no baseline; run driftpilot snapshot first")

        index = analysis.index
        for warning in index.warnings:
            _warn(warning)
        findings = analysis.findings
        if events is not None:
            findings = _merge_runtime(cfg, events, index, baselines, findings)
        attach_suggestions(findings, index, cfg)

        reports = cfg.state_dir / "reports"
        stamp, secrets = utc_timestamp(), cfg.secret_values()
        markdown_path = reports / "drift-report.md"
        report.write_markdown(findings, markdown_path, generated_at=stamp, secrets=secrets)
        report.write_json(
            findings, reports / "drift-report.json", generated_at=stamp, secrets=secrets
        )

    report.render_terminal(findings, console, report_path=Path(_display_path(markdown_path)))
    raise typer.Exit(code=1 if _fails(findings, fail_on) else 0)


def _merge_runtime(
    cfg: DriftConfig,
    events: Path,
    index: usage_scanner.UsageIndex,
    baselines: dict[tuple[str, str], Contract],
    findings: list[Finding],
) -> list[Finding]:
    """Add the findings from real traffic that the probes did not report themselves."""
    if not events.is_file():
        _warn(
            f"no events file at {_display_path(events)}; nothing to merge "
            "(the watcher only creates it when it sees drift)"
        )
        return findings
    known = {f.id for f in findings}
    runtime = runtime_findings(cfg, events, index, baselines, known)
    return sort_findings([*findings, *runtime])


def _observe(
    cfg: DriftConfig, store: ContractStore, offline: bool
) -> dict[tuple[str, str], Contract]:
    """The current contract of every endpoint: probed and saved, or (offline) the saved ones."""
    if offline:
        saved = store.all("observed")
        if not saved:
            _error("no observed contracts to reuse; run driftpilot check (without --offline) first")
            raise typer.Exit(code=2)
        return {(c.api, c.endpoint_id): c for c in saved}

    contracts: dict[tuple[str, str], Contract] = {}
    for api_name, _api, ep in probe.select_endpoints(cfg):
        if ep.kind == "webhook":  # sample files first: no network, fails fast
            contract = probe.snapshot_webhook(api_name, ep, cfg.probe)
            contracts[api_name, ep.id] = contract
    for result in probe.probe_all(cfg):
        contracts[result.contract.api, result.contract.endpoint_id] = result.contract
    for contract in contracts.values():
        store.save("observed", contract)
    return contracts


def _fails(findings: list[Finding], fail_on: FailOn) -> bool:
    if fail_on is FailOn.never:
        return False
    failing = {"BREAKING"} if fail_on is FailOn.breaking else {"BREAKING", "RISKY"}
    return any(f.severity in failing for f in findings)


@app.command()
def fix(
    ctx: typer.Context,
    config: ConfigOption = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Write fix.patch without touching any file.")
    ] = False,
    llm: Annotated[
        bool,
        typer.Option("--llm", help="Let the model draft fixes for assisted findings."),
    ] = False,
    llm_only: Annotated[
        bool,
        typer.Option(
            "--llm-only",
            help="Skip the rule-based fixers: the model fixes every finding (implies --llm).",
        ),
    ] = False,
    no_verify: Annotated[
        bool, typer.Option("--no-verify", help="Do not run the verify test command.")
    ] = False,
) -> None:
    """Apply verified fixes for the current findings, rolling back on failure."""
    with _exit_2_on_errors():
        cfg = load_config(_config_path(ctx, config))
        if (llm or llm_only) and not dry_run and (
            no_verify or not (cfg.resolved_test_command() or "").strip()
        ):
            _error("Model repairs require verify.test_command and verification enabled")
            raise typer.Exit(code=2)
        store = ContractStore(cfg.state_dir)
        baselines = store.all("baseline")
        if not baselines:
            _error("no baseline contracts found; run driftpilot snapshot first")
            raise typer.Exit(code=2)
        analysis = analyze(
            cfg,
            {(c.api, c.endpoint_id): c for c in baselines},
            {(c.api, c.endpoint_id): c for c in store.all("observed")},
        )
        comparison = analysis.comparison
        if comparison.missing_observations:
            api, endpoint = comparison.missing_observations[0]
            _error(f"no observed contract for {api}.{endpoint}; run driftpilot check first")
            raise typer.Exit(code=2)

        # A fresh scan, in this process: the byte offsets it records are what the fixers edit.
        index = analysis.index
        for warning in index.warnings:
            _warn(warning)
        findings = analysis.findings
        attach_suggestions(findings, index, cfg)
        outcome = run_fix(
            cfg, findings, index, dry_run=dry_run, verify=not no_verify, use_llm=llm or llm_only,
            llm_only=llm_only,
        )  # fmt: skip
        if not dry_run and outcome.applied:
            write_fix_record(cfg, findings, outcome, generated_at=utc_timestamp())

    _print_fix(cfg, findings, outcome, dry_run=dry_run, verify=not no_verify)
    raise typer.Exit(code=1 if outcome.remaining or outcome.rolled_back else 0)


def _finding_label(finding: Finding) -> str:
    change = finding.change
    where = f" {change.path}" if change.path else ""
    if change.new_path:
        where += f" -> {change.new_path}"
    return f"{change.api}.{change.endpoint_id} {change.kind}{where}"


def _print_fix(
    cfg: DriftConfig, findings: list[Finding], outcome: FixOutcome, *, dry_run: bool, verify: bool
) -> None:
    by_id = {f.id: f for f in findings}
    if not any(f.severity != "SAFE" for f in findings):
        console.print("Nothing to fix: no BREAKING or RISKY findings.")
        return
    if dry_run:
        console.print("Dry run: no file was changed. These findings would be fixed:")
    for finding_id in outcome.applied:
        verb = "would fix" if dry_run else "fixed"
        console.print(
            f"[green]{verb}[/] {escape(_safe_text(_finding_label(by_id[finding_id])))}",
            soft_wrap=True,
        )
        note = outcome.notes.get(finding_id, "")
        if note.startswith("fixed by "):
            console.print(f"    {escape(_safe_text(note))}", soft_wrap=True)
    for finding_id in outcome.remaining:
        finding = by_id[finding_id]
        note = outcome.notes.get(finding_id, "")
        console.print(
            f"[yellow]remains[/] {escape(_safe_text(_finding_label(finding)))}: "
            f"{escape(_safe_text(note))}",
            soft_wrap=True,
        )
        if finding.fix.suggestion:
            for line in finding.fix.suggestion.splitlines():
                console.print(f"    {escape(_safe_text(line))}", soft_wrap=True)
    if outcome.attempts > 1:
        console.print(f"The model needed {outcome.attempts} attempts (each from the original).")
    if outcome.rolled_back:
        console.print("[bold red]Rolled back:[/] every file is exactly as it was.")
        if outcome.rescan_output:
            console.print("What the re-scan still found after the edit:")
            for line in outcome.rescan_output.splitlines()[1:]:
                console.print(f"    {escape(_safe_text(line))}", soft_wrap=True)
        if outcome.verify_returncode not in (None, 0) and outcome.verify_output:
            console.print("Output of the verify command (last lines):")
            for line in outcome.verify_output.splitlines():
                console.print(f"    {escape(_safe_text(line))}", soft_wrap=True)
    elif outcome.applied and not dry_run and verify and cfg.resolved_test_command() is None:
        _warn("no verify command is configured (verify.test_command): the fix was not tested")
    patch = cfg.state_dir / "reports" / "fix.patch"
    console.print(f"Patch: {escape(_display_path(patch))}", soft_wrap=True)


@app.command()
def accept(
    ctx: typer.Context,
    config: ConfigOption = None,
    api: ApiOption = None,
    endpoint: EndpointOption = None,
) -> None:
    """Make the observed contracts the new baselines and archive the old ones."""
    with _exit_2_on_errors():
        cfg = load_config(_config_path(ctx, config))
        probe.select_endpoints(cfg, api, endpoint)  # unknown names: ConfigError, exit 2
        store = ContractStore(cfg.state_dir)
        # A failed probe is not a contract to promote: it would hide real drift from then on.
        for contract in store.all("observed"):
            if (api is None or contract.api == api) and (
                endpoint is None or contract.endpoint_id == endpoint
            ):
                if contract.error is not None:
                    _error(
                        f"cannot accept {contract.api}.{contract.endpoint_id}: its last probe "
                        f"failed ({contract.error}). Fix the cause and run driftpilot check again."
                    )
                    raise typer.Exit(code=2)
        moved = store.accept(api, endpoint)

    if not moved:
        console.print("Nothing to accept: no observed contracts. Run driftpilot check first.")
        return
    for path in moved:
        label = "archived" if path.relative_to(cfg.state_dir).parts[0] == "history" else "baseline"
        console.print(f"{label:<9} {escape(_display_path(path))}", soft_wrap=True)
    count = sum(1 for p in moved if p.relative_to(cfg.state_dir).parts[0] == "baseline")
    console.print(f"{count} baseline(s) updated; the old ones are in history/")


@app.command("pr")
def pr_command(
    ctx: typer.Context,
    config: ConfigOption = None,
    branch: Annotated[
        str | None,
        typer.Option("--branch", help="Branch name (default: driftpilot/<api>-<fingerprint>)."),
    ] = None,
    base: Annotated[
        str | None, typer.Option("--base", help="Base branch of the pull request (with --push).")
    ] = None,
    push: Annotated[
        bool,
        typer.Option("--push", help="Push the branch and open a draft pull request with gh."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Write the description only; change nothing in git."),
    ] = False,
) -> None:
    """Commit the fix on its own branch and prepare (or open) a draft pull request."""
    with _exit_2_on_errors():
        cfg = load_config(_config_path(ctx, config))
        result = create_pr(cfg, branch=branch, base=base, push=push, dry_run=dry_run)

    body = escape(_display_path(result.body_path))
    if result.dry_run:
        console.print(f"Dry run: git was not touched. Would commit on branch {result.branch}:")
    else:
        console.print(f"[green]Committed[/] {result.commit[:10]} on branch {result.branch}")
    for name in result.files:
        console.print(f"  {escape(name)}", soft_wrap=True)
    console.print(f"Pull request title: {escape(result.title)}", soft_wrap=True)
    console.print(f"Pull request description: {body}", soft_wrap=True)
    if result.url:
        console.print(f"[green]Draft pull request:[/] {result.url}", soft_wrap=True)
    elif not result.dry_run and not result.pushed:
        console.print(
            f"Next: git push -u origin {result.branch}, then open a draft pull request "
            f"with that description (or rerun with --push to let gh do it)."
        )


@app.command()
def discover(
    root: Annotated[Path, typer.Argument()] = Path("."),
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List Python HTTP calls offline without importing application code."""
    with _exit_2_on_errors():
        result = onboarding.discover(root)
    if as_json:
        typer.echo(json.dumps(asdict(result)))
        return
    for call in result.calls:
        typer.echo(f"{call.file}:{call.line}  {call.method} {call.origin}{call.path}")
    for warning in result.warnings:
        _warn(warning)
    typer.echo(f"{len(result.calls)} call(s), {len(result.warnings)} warning(s)")


@app.command()
def init(root: Annotated[Path, typer.Argument()] = Path(".")) -> None:
    """Create a review-only driftpilot.yaml from discovered calls."""
    with _exit_2_on_errors():
        result = onboarding.discover(root)
        for warning in result.warnings:
            _warn(warning)
        if not result.calls:
            _warn("No supported HTTP calls found. No configuration written.")
            raise typer.Exit(code=1)
        path = onboarding.initialize(root, result)
    typer.echo(f"Created {path}. Review endpoints, set probe: true where appropriate, "
               "then run driftpilot doctor.")


@app.command()
def doctor(ctx: typer.Context, config: ConfigOption = None) -> None:
    """Check local configuration and baseline coverage without contacting APIs."""
    with _exit_2_on_errors():
        errors, notes = onboarding.diagnose(load_config(_config_path(ctx, config)))
    for note in notes:
        typer.echo(note)
    for error in errors:
        _error(error)
    if errors:
        raise typer.Exit(code=1)
    typer.echo("Local configuration checks passed. Network access was not tested.")
