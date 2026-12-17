"""Agent-driven DriftPilot demo: a model fixes ShipDesk when its API (ParcelHub) changes.

    set GROQ_API_KEY=...            (PowerShell: $env:GROQ_API_KEY = "...")
    python demo/agentic/run_agentic_demo.py [--port N] [--keep] [--model M] [--attempts N]

What happens, in a scratch git repository under demo/agentic/.work (your checkout is never
modified):

  v1  snapshot the API; the app and its tests pass
  v2  the API renames a field, switches weight to grams and flattens the destination:
      DriftPilot finds it, ``fix --llm-only`` has the model rewrite the code (no rule-based
      patch at all), the tests prove it, ``pr`` puts it on a branch with a PR description
  v3  auth moves to a Bearer header and paging to cursors: same again

It needs a Groq key because the model really is called. It exits 0 when every stage behaved as
expected. Nothing here is mocked except the shipping API, which is ours.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from driftpilot.credentials import groq_key

AGENTIC_DIR = Path(__file__).resolve().parent
REPO_ROOT = AGENTIC_DIR.parent.parent
WORK_DIR = AGENTIC_DIR / ".work"
STEP_TIMEOUT_S = 600  # a model with a few retries can take minutes
HEALTH_TIMEOUT_S = 15
OUTPUT_ENCODING = sys.stdout.encoding or "utf-8"
API_KEY = "ph-demo-key"


class DemoFailure(Exception):
    """A stage did not behave as expected; the rest of the demo would be meaningless."""


@dataclass
class Check:
    stage: str
    what: str
    ok: bool
    note: str = ""


@dataclass
class Demo:
    port: int
    checks: list[Check] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def env(self) -> dict[str, str]:
        return {
            **{k: v for k, v in os.environ.items() if k != "GROQ_API_KEY"},
            "PARCELHUB_BASE_URL": self.base_url,
            "PARCELHUB_API_KEY": API_KEY,
            "PYTHONIOENCODING": OUTPUT_ENCODING,
        }


def say(text: str = "") -> None:
    print(text, flush=True)


def heading(text: str) -> None:
    say()
    say("=" * 78)
    say(text)
    say("=" * 78)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run(demo: Demo, label: str, args: list[str], *, cwd: Path | None = None, show: bool = True):
    """Run a command, show its output, return (exit code, output)."""
    say(f"\n$ {label}")
    env = demo.env
    if args == py("-m", "driftpilot", "-c", "driftpilot.yaml", "fix", "--llm-only"):
        env["GROQ_API_KEY"] = groq_key(REPO_ROOT)
    done = subprocess.run(
        args,
        cwd=cwd or WORK_DIR,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=STEP_TIMEOUT_S,
    )
    output = (done.stdout or "") + (done.stderr or "")
    if show:
        for line in output.rstrip().splitlines():
            say(f"    {line}")
    say(f"    -> exit {done.returncode}")
    return done.returncode, output


def py(*args: str) -> list[str]:
    return [sys.executable, *args]


def driftpilot(demo: Demo, *args: str, show: bool = True):
    label = "driftpilot " + " ".join(args)
    return run(demo, label, py("-m", "driftpilot", "-c", "driftpilot.yaml", *args), show=show)


def expect(demo: Demo, stage: str, what: str, ok: bool, note: str = "", *, critical=True) -> None:
    demo.checks.append(Check(stage, what, ok, note))
    say(f"    [{'ok' if ok else 'FAIL'}] {what}" + (f" ({note})" if note and not ok else ""))
    if critical and not ok:
        raise DemoFailure(f"{stage}: {what}")


def git(demo: Demo, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=WORK_DIR, capture_output=True, text=True, encoding="utf-8"
    )
    return done.stdout.strip()


def switch_version(demo: Demo, version: str) -> None:
    request = urllib.request.Request(
        f"{demo.base_url}/__admin/version",
        data=json.dumps({"version": version}).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        say(f"\n>>> the API now serves {json.loads(response.read())['version']}")


def report_summary(demo: Demo) -> dict:
    path = WORK_DIR / ".driftpilot" / "reports" / "drift-report.json"
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- setup


def setup(demo: Demo, model: str | None, attempts: int | None) -> None:
    if WORK_DIR.exists():
        shutil.rmtree(WORK_DIR, onerror=_writable)
    shutil.copytree(
        AGENTIC_DIR / "shipdesk",
        WORK_DIR / "shipdesk",
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"),
    )
    config = (AGENTIC_DIR / "driftpilot.yaml").read_text(encoding="utf-8")
    if model:
        config = config.replace("provider: groq", f"provider: groq\n  model: {model}")
    if attempts:
        config = config.replace("attempts: 3", f"attempts: {attempts}")
    (WORK_DIR / "driftpilot.yaml").write_text(config, encoding="utf-8")
    (WORK_DIR / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    git(demo, "init", "-q")
    git(demo, "symbolic-ref", "HEAD", "refs/heads/main")
    for key, value in (
        ("user.name", "ShipDesk Demo"),
        ("user.email", "demo@example.invalid"),
        ("core.autocrlf", "false"),
        ("commit.gpgsign", "false"),
    ):
        git(demo, "config", key, value)


def _writable(function, path, _exc) -> None:
    os.chmod(path, stat.S_IWRITE)
    function(path)


def start_server(demo: Demo) -> subprocess.Popen:
    server = subprocess.Popen(
        py(
            "-m", "uvicorn", "demo.agentic.parcelhub.app:app",
            "--host", "127.0.0.1", "--port", str(demo.port), "--log-level", "warning",
        ),  # fmt: skip
        cwd=REPO_ROOT,
        env=demo.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + HEALTH_TIMEOUT_S
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise DemoFailure("the ParcelHub server exited at startup")
        try:
            with urllib.request.urlopen(f"{demo.base_url}/healthz", timeout=1):
                return server
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    server.terminate()
    raise DemoFailure("the ParcelHub server did not become healthy in time")


# --------------------------------------------------------------------------- the stages


def tests(demo: Demo, stage: str, should_pass: bool) -> None:
    code, _ = run(demo, "pytest -q shipdesk", py("-m", "pytest", "-q", "shipdesk"))
    word = "pass" if should_pass else "fail"
    expect(demo, stage, f"the app's tests {word}", code == (0 if should_pass else 1))


def board(demo: Demo, stage: str) -> str:
    code, output = run(demo, "ShipDesk", py("shipdesk/main.py"))
    expect(demo, stage, "dispatch board rendered", code == 0 and bool(output.strip()))
    return output.strip()


def ai_fix_and_pr(demo: Demo, stage: str, reference: str, *, breaking: int, safe: int) -> str:
    code, output = driftpilot(demo, "check")
    expect(demo, stage, "check exits 1: the API drifted", code == 1)
    summary = report_summary(demo)["summary"]
    expect(
        demo, stage, f"{breaking} BREAKING and {safe} SAFE finding(s)",
        (summary["breaking"], summary["safe"]) == (breaking, safe), str(summary),
    )  # fmt: skip

    say("\n... the model is now rewriting the code (this is a real model call)")
    code, output = driftpilot(demo, "fix", "--llm-only")
    if code:
        patch = WORK_DIR / ".driftpilot" / "reports" / "fix.patch"
        if patch.exists() and patch.stat().st_size:
            say("Unverified proposal:")
            say(patch.read_text(encoding="utf-8"))
            say("End of proposal")
    expect(demo, stage, "model repair verified", code == 0)
    expect(demo, stage, "the model, not a rule, made every fix", "fixed by " in output)
    tests(demo, stage, should_pass=True)
    actual = board(demo, stage)
    expect(demo, stage, "dispatch output matches v1", actual == reference)
    say(git(demo, "diff", "--", "shipdesk"))
    code, _ = driftpilot(demo, "check")
    expect(demo, stage, "check is clean after the fix", code == 0)

    code, _ = driftpilot(demo, "pr")
    expect(demo, stage, "pr puts the fix on its own branch", code == 0)
    branch = git(demo, "rev-parse", "--abbrev-ref", "HEAD")
    expect(demo, stage, "the branch is driftpilot/...", branch.startswith("driftpilot/"), branch)
    say("\n  the commit:")
    for line in git(demo, "show", "--stat", "--format=%h %s", "HEAD").splitlines():
        say(f"    {line}")
    body = (WORK_DIR / ".driftpilot" / "reports" / "pr-body.md").read_text(encoding="utf-8")
    say("\n  the pull request description (first lines):")
    for line in body.splitlines()[:14]:
        say(f"    {line}")
    code, _ = driftpilot(demo, "accept", show=False)
    expect(demo, stage, "accept makes the observed API the new baseline", code == 0)
    return branch


def walk_through(demo: Demo) -> None:
    heading("v1: record what the API does today")
    code, _ = driftpilot(demo, "snapshot")
    expect(demo, "v1", "snapshot exits 0", code == 0)
    tests(demo, "v1", should_pass=True)
    reference = board(demo, "v1")
    git(demo, "add", "-A")
    git(demo, "commit", "-q", "-m", "ShipDesk on ParcelHub v1")

    heading("v2: renamed field, weight in grams, flattened destination")
    switch_version(demo, "v2")
    tests(demo, "v2", should_pass=False)
    first = ai_fix_and_pr(demo, "v2", reference, breaking=3, safe=3)

    heading("v3: auth moves to a Bearer header, paging moves to cursors")
    switch_version(demo, "v3")
    tests(demo, "v3", should_pass=False)
    second = ai_fix_and_pr(demo, "v3", reference, breaking=2, safe=0)
    expect(demo, "v3", "each API change got its own branch", first != second, f"{first} {second}")

    heading("result")
    say(git(demo, "log", "--oneline", "--graph", "--all"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=0, help="ParcelHub port (default: free)")
    parser.add_argument("--keep", action="store_true", help="keep demo/agentic/.work afterwards")
    parser.add_argument("--model", help="a Groq model id (default: openai/gpt-oss-120b)")
    parser.add_argument("--attempts", type=int, help="model attempts per fix (default: 3)")
    options = parser.parse_args()

    if not groq_key(REPO_ROOT):
        say("GROQ_API_KEY is not set. This demo calls a real model.")
        say("Set GROQ_API_KEY in the project root .env or in PowerShell:")
        say('    $env:GROQ_API_KEY = "gsk_..."')
        return 2

    demo = Demo(port=options.port or free_port())
    server: subprocess.Popen | None = None
    failure = ""
    try:
        setup(demo, options.model, options.attempts)
        server = start_server(demo)
        say(f"ParcelHub is running at {demo.base_url}; working in {WORK_DIR}")
        walk_through(demo)
    except DemoFailure as exc:
        failure = str(exc)
    except subprocess.TimeoutExpired as exc:
        failure = f"a command timed out: {exc.cmd}"
    finally:
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
        if not options.keep:
            shutil.rmtree(WORK_DIR, ignore_errors=True)

    heading("summary")
    for check in demo.checks:
        say(f"  [{'ok' if check.ok else 'FAIL'}] {check.stage}: {check.what}")
    failed = [c for c in demo.checks if not c.ok]
    if failure or failed:
        say(f"\nThe demo stopped: {failure or failed[0].what}")
        return 1
    say(f"\nAll {len(demo.checks)} checks passed: the model fixed both API changes, and the "
        "tests proved it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
