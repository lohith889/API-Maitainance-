"""Local CLI for the experimental agent."""

import json
from pathlib import Path
from typing import Annotated

import typer

from driftpilot.config import ConfigError, load_config
from driftpilot.credentials import groq_key

from .service import directory, run

app = typer.Typer(no_args_is_help=True, help="Investigate saved API drift in a Python repository.")


def config_for(ctx, config):
    try:
        cfg = load_config(config or (ctx.obj or {}).get("config") or Path("driftpilot.yaml"))
        directory(cfg)
        return cfg
    except (ConfigError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None


@app.command("run")
def start(
    ctx: typer.Context,
    config: Annotated[Path | None, typer.Option("-c", "--config")] = None,
    share: bool = typer.Option(
        False,
        "--share-with-groq",
        help="Allow model-selected Python excerpts, contract changes and test output to Groq.",
    ),
    checks: Annotated[
        Path | None, typer.Option("--checks", help="Independent unittest file outside checkout.")
    ] = None,
    limit: int = typer.Option(24, "--max-actions", min=1, max=40),
):
    """Inspect the latest saved comparison. Without sharing, produce an offline inventory."""
    cfg = config_for(ctx, config)
    oracle = None
    if checks:
        if checks.resolve().is_relative_to(cfg.config_dir) or not checks.is_file():
            typer.echo("Provide an independent test file outside the checkout.", err=True)
            raise typer.Exit(2)
        oracle = checks.read_text(encoding="utf8")
    key = groq_key(cfg.config_dir) if share else ""
    if share and not key:
        typer.echo("GROQ_API_KEY is unavailable.", err=True)
        raise typer.Exit(2)
    path = run(cfg, key=key, oracle=oracle, limit=limit)
    data = json.loads(path.read_text(encoding="utf8"))
    typer.echo(f"{data['status']} - {data['reason']}\n{path.parent / 'report.md'}")
    if data["status"] not in {"verified", "unaffected"}:
        raise typer.Exit(1)


def latest(ctx, config):
    reports = list(directory(config_for(ctx, config)).glob("*/report.json"))
    if not reports:
        typer.echo("No agent reports yet.", err=True)
        raise typer.Exit(1)
    return max(reports, key=lambda p: p.stat().st_mtime_ns)


@app.command()
def status(
    ctx: typer.Context, config: Annotated[Path | None, typer.Option("-c", "--config")] = None
):
    """Print the latest local job status."""
    data = json.loads(latest(ctx, config).read_text(encoding="utf8"))
    progress = ""
    if data["status"] == "running" and "last_tool" in data:
        progress = f" step {data['actions_started']} ({data['last_tool']})"
    typer.echo(f"{data['job']} {data['status']}{progress}")


@app.command()
def report(
    ctx: typer.Context, config: Annotated[Path | None, typer.Option("-c", "--config")] = None
):
    """Print the latest local report."""
    path = latest(ctx, config).with_name("report.md")
    typer.echo(path.read_text(encoding="utf8") if path.exists() else "Report pending")
