"""``driftpilot pr``: put a fix on its own branch, commit it, and optionally open a draft PR.

It runs after ``check`` and ``fix``. What it does, in order:

1. finds the git repository that holds the config, and reads ``reports/drift-report.json``;
2. lists the files under ``code.paths`` that ``fix`` changed (nothing else is ever staged);
3. writes the pull request description to ``reports/pr-body.md``: what drifted, how it was
   checked, how to undo it, and the patch (every credential shown as ``***``);
4. unless ``dry_run``: creates the branch ``driftpilot/<api>-<fingerprint>``, commits, and with
   ``push`` pushes it and opens a **draft** pull request with ``gh``.

It never force-pushes, never merges, never approves, and adds no commit to your current branch:
the commit lands on a new branch, which is checked out. All commands go through ``runner`` so
tests can fake the ones that leave the machine.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from driftpilot import report
from driftpilot.config import DriftConfig

MAX_PATCH_CHARS = 60_000
MAX_STDERR = 400


class PrError(Exception):
    """The pull request could not be prepared. The message says what to fix."""


@dataclass
class PrResult:
    branch: str
    commit: str | None  # None for a dry run
    title: str
    body_path: Path
    files: list[str]
    pushed: bool = False
    url: str | None = None
    dry_run: bool = False


def create_pr(
    cfg: DriftConfig,
    *,
    branch: str | None = None,
    base: str | None = None,
    push: bool = False,
    dry_run: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> PrResult:
    secrets = cfg.secret_values()
    root = _repo_root(cfg, runner)
    findings, record = _load_findings(cfg)
    if not findings:
        raise PrError("the drift report has no BREAKING or RISKY findings: nothing to fix")

    files = _changed_code_files(cfg, root, runner)
    if not files:
        raise PrError(
            "nothing to commit: no file under code.paths has changes. Run driftpilot fix first."
        )
    staged = [name for name in _staged_files(root, runner) if name not in files]
    if staged:
        raise PrError(
            "other changes are staged (" + ", ".join(sorted(staged)[:5]) + "); "
            "commit or unstage them first, so the pull request holds only the fix"
        )

    name = branch or _default_branch(findings)
    _check_branch(name, root, runner)
    title = report.redact(_title(findings), secrets)
    patch = _git(runner, root, "diff", "HEAD", "--", *files).stdout
    body = report.redact(_body(cfg, findings, patch, name, record), secrets)
    body_path = cfg.state_dir / "reports" / "pr-body.md"
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_bytes(body.encode("utf-8"))

    if dry_run:
        return PrResult(name, None, title, body_path, files, dry_run=True)

    original = _git(runner, root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    _git(runner, root, "checkout", "-b", name)
    try:
        _git(runner, root, "add", "--", *files)
        summary = report.redact(_commit_summary(findings), secrets)
        _git(runner, root, "commit", "-m", title, "-m", summary)
    except PrError:
        _git(runner, root, "checkout", original, check=False)  # the changes come back with us
        raise
    commit = _git(runner, root, "rev-parse", "HEAD").stdout.strip()
    result = PrResult(name, commit, title, body_path, files)

    if push:
        _git(runner, root, "push", "-u", "origin", name)
        result.pushed = True
        command = ["gh", "pr", "create", "--draft", "--title", title, "--body-file", str(body_path)]
        if base:
            command += ["--base", base]
        done = _run(runner, command, root)
        if done.returncode != 0:
            raise PrError(
                f"gh pr create failed ({_tail(done, secrets)}). The branch {name} is pushed: "
                f"open the pull request from it, with {body_path} as the description."
            )
        urls = [ln.strip() for ln in (done.stdout or "").splitlines() if ln.startswith("http")]
        result.url = urls[-1] if urls else None
    return result


# --------------------------------------------------------------------------- git


def _run(runner: Callable[..., Any], args: list[str], cwd: Path) -> Any:
    try:
        return runner(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except FileNotFoundError:
        raise PrError(f"{args[0]} was not found on PATH; install it to use this command") from None
    except subprocess.TimeoutExpired:
        raise PrError(f"`{' '.join(args[:3])}` timed out") from None


def _git(
    runner: Callable[..., Any], root: Path, *args: str, check: bool = True
) -> Any:
    done = _run(runner, ["git", *args], root)
    if check and done.returncode != 0:
        raise PrError(f"git {args[0]} failed: {_tail(done)}")
    return done


def _tail(done: Any, secrets: set[str] | frozenset[str] = frozenset()) -> str:
    text = " ".join(f"{done.stderr or ''} {done.stdout or ''}".split())
    return report.redact(text, secrets)[-MAX_STDERR:] or f"exit {done.returncode}"


def _repo_root(cfg: DriftConfig, runner: Callable[..., Any]) -> Path:
    done = _run(runner, ["git", "rev-parse", "--show-toplevel"], cfg.config_dir)
    if done.returncode != 0 or not (done.stdout or "").strip():
        raise PrError(f"{cfg.config_dir} is not inside a git repository")
    return Path(done.stdout.strip())


def _changed_code_files(cfg: DriftConfig, root: Path, runner: Callable[..., Any]) -> list[str]:
    paths = [p.as_posix() for p in cfg.code.paths]
    done = _git(
        runner, root, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--", *paths
    )
    entries = (done.stdout or "").split("\0")
    files: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        if entry[0] in "RC":  # a rename or copy is followed by the original path
            index += 1
        files.append(entry[3:])
    # `fix` only ever edits Python source: a tracked .pyc that changed because the app ran, or any
    # other file that happens to sit under code.paths, must not ride along in the commit.
    return sorted({f for f in files if f.endswith(".py") and "__pycache__" not in f.split("/")})


def _staged_files(root: Path, runner: Callable[..., Any]) -> list[str]:
    done = _git(runner, root, "diff", "--cached", "--name-only", "-z")
    return [name for name in (done.stdout or "").split("\0") if name]


def _check_branch(name: str, root: Path, runner: Callable[..., Any]) -> None:
    if _git(runner, root, "check-ref-format", "--branch", name, check=False).returncode != 0:
        raise PrError(f"{name!r} is not a valid branch name")
    ref = f"refs/heads/{name}"
    if _git(runner, root, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0:
        raise PrError(f"the branch {name} already exists; pick another with --branch")


# --------------------------------------------------------------------------- the text


def _read_json(path: Path, what: str) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PrError(f"cannot read {path}; run driftpilot {what} again") from None
    if not isinstance(document, dict):
        raise PrError(f"{path} is not a DriftPilot file; run driftpilot {what} again")
    return document


def _load_findings(cfg: DriftConfig) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """What the commit is for, and the fix record it came from (None: the drift report).

    ``fix`` leaves ``reports/last-fix.json``: the findings it kept. That is preferred, because
    a clean ``check`` after the fix rewrites ``drift-report.json`` without them.
    """
    reports = cfg.state_dir / "reports"
    record_path = reports / "last-fix.json"
    if record_path.exists():
        record = _read_json(record_path, "fix")
        if record.get("rolled_back") or not record.get("applied"):
            raise PrError(
                "the last driftpilot fix kept no change (it was rolled back or fixed nothing); "
                "run driftpilot fix again"
            )
        return [f for f in record["applied"] if f.get("severity") != "SAFE"], record
    path = reports / "drift-report.json"
    if not path.exists():
        raise PrError(f"no drift report at {path}; run driftpilot check (and driftpilot fix) first")
    document = _read_json(path, "check")
    return [f for f in document.get("findings", []) if f.get("severity") != "SAFE"], None


def _default_branch(findings: list[dict[str, Any]]) -> str:
    apis = sorted({f["change"]["api"] for f in findings})
    ids = "|".join(sorted(f["id"] for f in findings))
    return f"driftpilot/{'-'.join(apis)}-{hashlib.sha1(ids.encode()).hexdigest()[:12]}"


def _title(findings: list[dict[str, Any]]) -> str:
    apis = ", ".join(sorted({f["change"]["api"] for f in findings}))
    count = len(findings)
    return f"DriftPilot: fix {apis} API drift ({count} change{'s' if count != 1 else ''})"


def _describe(finding: dict[str, Any]) -> str:
    change = finding["change"]
    where = f" `{change['path']}`" if change.get("path") else ""
    if change.get("new_path"):
        where += f" -> `{change['new_path']}`"
    return f"{change['kind']}{where}"


def _commit_summary(findings: list[dict[str, Any]]) -> str:
    lines = [f"- {f['severity']}: {_describe(f).replace('`', '')}" for f in findings]
    lines += ["", "Generated by DriftPilot. Review it like any other change."]
    return "\n".join(lines)


def _body(
    cfg: DriftConfig,
    findings: list[dict[str, Any]],
    patch: str,
    branch: str,
    record: dict[str, Any] | None = None,
) -> str:
    notes = (record or {}).get("notes", {})
    apis = ", ".join(f"`{a}`" for a in sorted({f["change"]["api"] for f in findings}))
    lines = [
        f"## DriftPilot: API drift fix for {apis}",
        "",
        "DriftPilot compared what the API returns now with the contract recorded when this code "
        "last worked, found the changes below, traced where this code uses them, and rewrote "
        "the affected code.",
        "",
        "| Severity | Endpoint | Change | How it is fixed |",
        "|---|---|---|---|",
    ]
    for finding in findings:
        change = finding["change"]
        fix = finding.get("fix", {})
        said = notes.get(finding.get("id"), "")
        how = said if said.startswith("fixed by") else str(fix.get("description", ""))
        how = " ".join(how.split()).replace("|", "/")
        endpoint = f"{change['api']}.{change['endpoint_id']}"
        lines.append(f"| {finding['severity']} | `{endpoint}` | {_describe(finding)} | {how} |")
    shown = patch[:MAX_PATCH_CHARS].rstrip()
    if len(patch) > MAX_PATCH_CHARS:
        shown += "\n... (patch truncated)"
    command = cfg.verify.test_command
    tested = (
        f"and the project's tests pass (`{command}`)."
        if command
        else "(no test command is configured, so the tests were **not** run)."
    )
    lines += [
        "",
        "### How this was checked",
        "",
        f"`driftpilot fix` keeps an edit only if a fresh scan rates the finding SAFE {tested}",
        "Otherwise every file is restored byte for byte."
        + (
            f" This fix took {record['attempts']} attempt(s); each started from the original files."
            if record and record.get("attempts")
            else ""
        ),
        "",
        "### Review",
        "",
        "This is a **draft**: some or all of these edits may have been written by a language "
        "model. Read the diff like any other change. The bot never approves or merges.",
        "",
        "### Rolling back",
        "",
        f"Close this pull request, or `git revert` the commit on `{branch}`.",
        "",
        "### After merging",
        "",
        "Run `driftpilot accept` so the observed contract becomes the new baseline, and commit "
        "`.driftpilot/baseline/` and `.driftpilot/history/`.",
        "",
        "<details><summary>Patch</summary>",
        "",
        "```diff",
        shown,
        "```",
        "",
        "</details>",
        "",
    ]
    return "\n".join(lines)
