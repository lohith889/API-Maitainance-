"""Cross-platform walkthrough of the PayFlow demo (CLAUDE.md section 5.4).

    python demo/run_demo.py [--port N] [--keep] [--llm] [--non-interactive]

It copies the billing app to ``demo/.work/``, starts the fake PayFlow API on 127.0.0.1, and walks
DriftPilot through v1 (snapshot), v2 (check, fix, accept) and v3 (check, a fix that rolls back).
It exits 0 when every stage behaved as expected. Your checkout is never modified.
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
from dataclasses import dataclass, field
from pathlib import Path

DEMO_DIR = Path(__file__).resolve().parent
REPO_ROOT = DEMO_DIR.parent
WORK_DIR = DEMO_DIR / ".work"
STEP_TIMEOUT_S = 180
HEALTH_TIMEOUT_S = 15
OUTPUT_ENCODING = sys.stdout.encoding or "utf-8"


@dataclass
class Check:
    stage: str
    what: str
    ok: bool
    note: str = ""


@dataclass
class Demo:
    port: int
    interactive: bool
    use_llm: bool
    api_key: str
    checks: list[Check] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            "PAYFLOW_BASE_URL": self.base_url,
            "PAYFLOW_API_KEY": self.api_key,
            # Children write in the encoding our own stdout has, so the CLI's ASCII fallback
            # (instead of "?") applies on a legacy Windows code page.
            "PYTHONIOENCODING": OUTPUT_ENCODING,
        }


def say(text: str = "") -> None:
    print(text, flush=True)


def heading(text: str) -> None:
    say()
    say("=" * 78)
    say(text)
    say("=" * 78)


def pause(demo: Demo) -> None:
    if demo.interactive and sys.stdin.isatty():
        input("  [press Enter to continue] ")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _force_remove(function, path, _exc_info) -> None:
    """rmtree helper for Windows: clear the read-only bit and retry."""
    os.chmod(path, stat.S_IWRITE)
    function(path)


def remove_work_dir() -> None:
    if WORK_DIR.exists():
        shutil.rmtree(WORK_DIR, onerror=_force_remove)


def setup_work_dir() -> None:
    remove_work_dir()
    shutil.copytree(
        DEMO_DIR / "consumer",
        WORK_DIR / "consumer",
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"),
    )
    shutil.copy2(DEMO_DIR / "driftpilot.yaml", WORK_DIR / "driftpilot.yaml")


def start_server(demo: Demo) -> subprocess.Popen:
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "demo.provider.app:app",
            "--host", "127.0.0.1", "--port", str(demo.port), "--log-level", "warning",
        ],  # fmt: skip
        cwd=REPO_ROOT,
        env=demo.env,
    )
    import urllib.error
    import urllib.request

    deadline = time.monotonic() + HEALTH_TIMEOUT_S
    while True:
        if proc.poll() is not None:
            raise RuntimeError("the demo server exited before it was ready")
        try:
            with urllib.request.urlopen(f"{demo.base_url}/healthz", timeout=1) as response:
                if response.status == 200:
                    return proc
        except (urllib.error.URLError, OSError):
            pass
        if time.monotonic() > deadline:
            proc.terminate()
            raise RuntimeError(f"the demo server did not answer /healthz in {HEALTH_TIMEOUT_S} s")
        time.sleep(0.1)


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def switch_version(demo: Demo, version: str) -> None:
    import urllib.request

    request = urllib.request.Request(
        f"{demo.base_url}/__admin/version",
        data=json.dumps({"version": version}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200
    say(f"  provider is now {version}")


def run(demo: Demo, label: str, *argv: str) -> subprocess.CompletedProcess[str]:
    say(f"\n$ {label}")
    proc = subprocess.run(
        [sys.executable, *argv],
        cwd=WORK_DIR,
        env=demo.env,
        capture_output=True,
        text=True,
        encoding=OUTPUT_ENCODING,
        errors="replace",
        timeout=STEP_TIMEOUT_S,
    )
    text = (proc.stdout + proc.stderr).rstrip()
    for line in text.splitlines():
        say(f"    {line}")
    say(f"  -> exit {proc.returncode}")
    return proc


def driftpilot(demo: Demo, *args: str) -> subprocess.CompletedProcess[str]:
    config = str(Path("demo") / ".work" / "driftpilot.yaml")
    label = "driftpilot -c " + config.replace("\\", "/") + " " + " ".join(args)
    return run(demo, label, "-m", "driftpilot", "-c", str(WORK_DIR / "driftpilot.yaml"), *args)


def consumer_tests(demo: Demo) -> subprocess.CompletedProcess[str]:
    return run(demo, "python -m pytest -q consumer", "-m", "pytest", "-q", "consumer")


def expect(demo: Demo, stage: str, what: str, ok: bool, note: str = "") -> bool:
    demo.checks.append(Check(stage, what, ok, note))
    say(f"  [{'ok' if ok else 'FAIL'}] {what}" + (f" ({note})" if note and not ok else ""))
    return ok


def expect_exit(demo: Demo, stage: str, what: str, proc, wanted: int | str) -> bool:
    """``wanted`` is an exit code, or "nonzero"."""
    ok = proc.returncode != 0 if wanted == "nonzero" else proc.returncode == wanted
    return expect(demo, stage, f"{what}: exit {wanted}", ok, f"got {proc.returncode}")


def consumer_sources() -> dict[str, bytes]:
    return {
        path.relative_to(WORK_DIR).as_posix(): path.read_bytes()
        for path in sorted((WORK_DIR / "consumer").rglob("*"))
        if path.is_file() and not {"__pycache__", ".pytest_cache"} & set(path.parts)
    }


def read_report(name: str = "drift-report.json") -> dict:
    return json.loads((WORK_DIR / ".driftpilot" / "reports" / name).read_text(encoding="utf-8"))


def find(report: dict, kind: str) -> dict | None:
    return next((f for f in report["findings"] if f["change"]["kind"] == kind), None)


def plan_of(finding: dict | None) -> tuple[str, str, str | None] | None:
    if finding is None:
        return None
    return finding["severity"], finding["fix"]["strategy"], finding["fix"]["fixer"]


def expect_plan(demo: Demo, stage: str, report: dict, kind: str, wanted: tuple) -> bool:
    got = plan_of(find(report, kind))
    label = " / ".join(wanted)
    return expect(demo, stage, f"{kind} is {label}", got == wanted, f"got {got}")


def stage_v1(demo: Demo) -> None:
    heading("v1: the provider as it is today. Record a baseline.")
    switch_version(demo, "v1")
    expect_exit(demo, "v1", "snapshot", driftpilot(demo, "snapshot"), 0)
    expect_exit(demo, "v1", "consumer tests pass", consumer_tests(demo), 0)
    pause(demo)


def stage_v2(demo: Demo) -> None:
    heading("v2: amount -> amount_due, number becomes an int, memo removed, currency added.")
    switch_version(demo, "v2")
    expect_exit(demo, "v2", "consumer tests now fail", consumer_tests(demo), "nonzero")
    expect_exit(demo, "v2", "check", driftpilot(demo, "check"), 1)
    report = read_report()
    wanted_summary = {"breaking": 2, "risky": 0, "safe": 2}
    expect(demo, "v2", "2 BREAKING and 2 SAFE", report["summary"] == wanted_summary,
           str(report["summary"]))  # fmt: skip
    expect_plan(demo, "v2", report, "field_renamed", ("BREAKING", "auto", "rename_key"))
    expect_plan(demo, "v2", report, "type_changed", ("BREAKING", "auto", "type_coerce"))
    pause(demo)

    expect_exit(demo, "v2", "fix", driftpilot(demo, "fix"), 0)
    billing = (WORK_DIR / "consumer" / "billing.py").read_text(encoding="utf-8")
    expect(demo, "v2", 'billing.py now reads "amount_due"', 'inv["amount_due"]' in billing)
    expect(demo, "v2", 'billing.py now wraps str(inv["number"])', 'str(inv["number"])' in billing)
    expect_exit(demo, "v2", "consumer tests pass again", consumer_tests(demo), 0)
    expect_exit(demo, "v2", "check is clean", driftpilot(demo, "check"), 0)
    expect_exit(demo, "v2", "accept", driftpilot(demo, "accept"), 0)
    pause(demo)


def stage_v3(demo: Demo) -> None:
    heading("v3: auth moves to a Bearer header, pagination moves to cursor / next_cursor.")
    switch_version(demo, "v3")
    after_v2 = consumer_sources()
    expect_exit(demo, "v3", "check", driftpilot(demo, "check"), 1)
    report = read_report()
    expect_plan(demo, "v3", report, "auth_changed", ("BREAKING", "auto", "auth_move"))
    expect_plan(demo, "v3", report, "pagination_changed", ("BREAKING", "assisted", "pagination"))
    paging = find(report, "pagination_changed")
    pause(demo)

    proc = driftpilot(demo, "fix")
    expect_exit(demo, "v3", "fix (the pagination change cannot be fixed mechanically)", proc, 1)
    expect(demo, "v3", "everything was rolled back", "Rolled back" in proc.stdout + proc.stderr)
    expect(demo, "v3", "consumer files are byte-identical to the v2 state",
           consumer_sources() == after_v2)  # fmt: skip
    suggestion = (paging or {}).get("fix", {}).get("suggestion") or ""
    markdown = (WORK_DIR / ".driftpilot" / "reports" / "drift-report.md").read_text(
        encoding="utf-8"
    )
    expect(demo, "v3", "the report suggests a cursor / next_cursor loop",
           "next_cursor" in suggestion and "next_cursor" in markdown)  # fmt: skip
    pause(demo)

    if demo.use_llm:
        stage_llm(demo)


def stage_llm(demo: Demo) -> None:
    heading("v3 with --llm: Claude drafts the pagination rewrite; kept only if the tests pass.")
    proc = driftpilot(demo, "fix", "--llm")
    output = proc.stdout + proc.stderr
    if "LLM unavailable" in output:
        say("  skipped: no Anthropic credentials (run `ant auth login` or set ANTHROPIC_API_KEY,")
        say("  and `pip install 'driftpilot[llm]'`)")
        return
    expect_exit(demo, "v3 --llm", "fix --llm", proc, 0)
    expect_exit(demo, "v3 --llm", "consumer tests pass", consumer_tests(demo), 0)


def summary(demo: Demo) -> bool:
    heading("Summary")
    for item in demo.checks:
        say(f"  [{'ok' if item.ok else 'FAIL'}] {item.stage}: {item.what}")
    failed = [item for item in demo.checks if not item.ok]
    say()
    if failed:
        say(f"{len(failed)} of {len(demo.checks)} checks FAILED.")
    else:
        say(f"All {len(demo.checks)} checks passed: every stage behaved as expected.")
    return not failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Walk through the DriftPilot PayFlow demo.")
    parser.add_argument("--port", type=int, default=0, help="server port (default: a free port)")
    parser.add_argument("--keep", action="store_true", help="keep demo/.work/ afterwards")
    parser.add_argument("--llm", action="store_true", help="also try `fix --llm` on v3")
    parser.add_argument("--non-interactive", action="store_true", help="never pause for Enter")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass

    demo = Demo(
        port=args.port or free_port(),
        interactive=not args.non_interactive,
        use_llm=args.llm,
        api_key=os.environ.get("PAYFLOW_API_KEY") or "demo-key",
    )
    server: subprocess.Popen | None = None
    try:
        setup_work_dir()
        say(f"Working copy: {WORK_DIR}")
        server = start_server(demo)
        say(f"PayFlow demo API on {demo.base_url}")
        stage_v1(demo)
        stage_v2(demo)
        stage_v3(demo)
    except Exception as error:
        say(f"\ndemo aborted: {type(error).__name__}: {error}")
        demo.checks.append(Check("setup", "demo ran to the end", False, str(error)))
    finally:
        if server is not None:
            stop_server(server)
        if not args.keep:
            remove_work_dir()
    return 0 if summary(demo) else 1


if __name__ == "__main__":
    raise SystemExit(main())
