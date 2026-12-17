"""Order Hub demo: drive the repository agent against a six-API app, live, in your editor.

    python -m demo.orderhub serve                 terminal 1: the six provider APIs
    python -m demo.orderhub setup                 make the app checkout (demo/.hub/shop)
    python -m demo.orderhub drift shipping        a provider changes; prints what to run next
    python -m demo.orderhub undo shipping         put one provider back to v1
    python -m demo.orderhub status                provider versions and the app's git status
    python -m demo.orderhub master                every incident, unattended, with a scorecard

Inside the app checkout (open demo/.hub/shop in VS Code; its terminals are preconfigured):

    python -m hub.main                            the app against the live providers
    driftpilot snapshot                           once, while every provider is v1
    driftpilot check                              after a drift
    driftpilot agent run --share-with-groq --checks ../checks/test_<api>.py --apply

The agent is told nothing but the saved contract change and the repository root. It chooses
what to read, plans, edits, runs the tests in the sandbox, and is verified by held-out checks it
never sees (../checks). Only a verified candidate is written into the checkout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from demo.orderhub.incidents import INCIDENTS, ORIGIN, PORT, SHOP_TEMPLATE

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
DEFAULT_DIR = REPO_ROOT / "demo" / ".hub"
GIT_ID = ["-c", "user.name=Order Hub developer", "-c", "user.email=dev@orderhub.invalid"]
UNITTEST = (
    "import sys,unittest; sys.path.insert(0,'.'); "
    "s=unittest.defaultTestLoader.discover('tests',sys.argv[1]); "
    "r=unittest.TextTestRunner(verbosity=1).run(s); "
    "sys.exit(0 if r.wasSuccessful() and r.testsRun else 1)"
)


# --------------------------------------------------------------------------- helpers


def say(text: str = "") -> None:
    print(text, flush=True)


def shop_dir(base: Path) -> Path:
    return base / "shop"


def checks_dir(base: Path) -> Path:
    return base / "checks"


def write(path: Path, text: str) -> None:
    """Exact bytes, LF endings, on every OS."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _rmtree(path: Path) -> None:
    def retry(func, name, _exc):
        os.chmod(name, stat.S_IWRITE)
        func(name)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:  # pragma: no cover
        shutil.rmtree(path, onerror=lambda f, n, e: retry(f, n, e))


def provider(path: str, body: dict | None = None, timeout: float = 3.0):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        ORIGIN + path, data=data, method="GET" if body is None else "POST"
    )
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (localhost)
        return json.loads(response.read())


def provider_up() -> bool:
    try:
        return provider("/healthz", timeout=1.0).get("ok") is True
    except (OSError, ValueError):
        return False


def wsl_distro() -> str | None:
    """The WSL distro for the agent's sandbox: $DRIFTPILOT_WSL_DISTRO, else an Ubuntu."""
    if os.environ.get("DRIFTPILOT_WSL_DISTRO"):
        return os.environ["DRIFTPILOT_WSL_DISTRO"]
    if sys.platform != "win32":
        return None
    try:
        raw = subprocess.run(["wsl.exe", "-l", "-q"], capture_output=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    names = [n.strip() for n in raw.decode("utf-16-le", "ignore").splitlines() if n.strip()]
    if "Ubuntu" in names:
        return "Ubuntu"
    return next((n for n in names if n.lower().startswith("ubuntu")), None)


def groq_key_from_repo() -> str:
    from driftpilot.credentials import groq_key

    return groq_key(REPO_ROOT)


def git(shop: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *GIT_ID, *args], cwd=shop, capture_output=True, text=True, check=check
    )


def run_unittest(folder: Path, extra: dict[str, str] | None = None, pattern="test*.py"):
    """Run a checkout's tests on this machine, in a scratch copy (never in place)."""
    with tempfile.TemporaryDirectory() as tmp:
        for path in folder.rglob("*.py"):
            rel = path.relative_to(folder)
            if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
                continue
            target = Path(tmp, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
        for name, text in (extra or {}).items():
            write(Path(tmp, name), text)
        proc = subprocess.run(
            [sys.executable, "-I", "-c", UNITTEST, pattern],
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=120,
        )
    ran = re.search(r"^Ran (\d+) test", proc.stderr, re.M)
    return proc.returncode == 0, int(ran[1]) if ran else 0, proc.stderr


# --------------------------------------------------------------------------- setup


def setup(base: Path, *, force: bool = False, quiet: bool = False) -> Path:
    shop = shop_dir(base)
    if base.exists():
        if not force:
            raise SystemExit(f"{base} exists. Use --force to recreate it (it is deleted first).")
        _rmtree(base)
    for path in SHOP_TEMPLATE.rglob("*"):
        rel = path.relative_to(SHOP_TEMPLATE)
        if path.is_dir() or "__pycache__" in rel.parts:
            continue
        target = shop / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    for api, incident in INCIDENTS.items():
        write(shop / "tests" / f"test_{api}.py", incident.replay_test("v1"))
        write(checks_dir(base) / f"test_{api}.py", incident.checks())
    write(shop / ".gitignore", "__pycache__/\n.driftpilot/\n.env\n.vscode/\n")
    write(
        base / "README.txt",
        "Order Hub demo workspace (generated; safe to delete).\n"
        "shop/   the application checkout the agent works on: open it in VS Code\n"
        "checks/ independent checks the agent never sees (one file per incident)\n",
    )
    key = groq_key_from_repo()
    if key:
        write(shop / ".env", f"GROQ_API_KEY={key}\n")
    scripts = Path(sys.executable).parent
    env = {"PATH": f"{scripts}{os.pathsep}${{env:PATH}}", "PYTHONPATH": str(REPO_ROOT)}
    distro = wsl_distro()
    if distro:
        env["DRIFTPILOT_WSL_DISTRO"] = distro
    settings = {
        "terminal.integrated.env.windows": env,
        "terminal.integrated.env.linux": {k: env[k] for k in ("PATH", "PYTHONPATH")},
        "terminal.integrated.env.osx": {k: env[k] for k in ("PATH", "PYTHONPATH")},
        "python.defaultInterpreterPath": sys.executable,
        "files.exclude": {"**/__pycache__": True},
    }
    write(shop / ".vscode" / "settings.json", json.dumps(settings, indent=2) + "\n")
    git(shop, "init", "-q", "-b", "main")
    git(shop, "add", "-A")
    git(shop, "commit", "-q", "-m", "Order Hub: baseline against v1 providers")
    if not quiet:
        say(f"Created {shop}")
        say(f"  independent checks: {checks_dir(base)}")
        say(f"  Groq key copied to shop/.env: {'yes' if key else 'NO (add GROQ_API_KEY)'}")
        say(f"  sandbox WSL distro: {distro or 'not found (agent tests will be blocked)'}")
        say("\nNext:")
        say("  1. python -m demo.orderhub serve      (in its own terminal, if not running)")
        say(f"  2. code \"{shop}\"                    (open the app in VS Code)")
        say("  3. in the app's terminal: python -m hub.main ; driftpilot snapshot")
        say("  4. python -m demo.orderhub drift shipping")
    return shop


# --------------------------------------------------------------------------- drift


def drift(base: Path, api: str, *, quiet: bool = False) -> None:
    incident = INCIDENTS[api]
    provider("/__admin/version", {"api": api, "version": "v2"})
    shop = shop_dir(base)
    if shop.exists():
        write(shop / "tests" / f"test_{api}.py", incident.replay_test("v2"))
    if quiet:
        return
    say(f"Provider '{api}' is now v2: {incident.change}")
    say(f"The team re-recorded tests/test_{api}.py from the new response (it now fails).")
    say("\nIn the app's terminal:")
    say("  python -m hub.main                 # see what broke")
    say("  driftpilot check                   # DriftPilot detects the contract change")
    say(
        "  driftpilot agent run --share-with-groq "
        f"--checks ../checks/test_{api}.py --apply"
    )
    say("  git diff                           # review what the agent changed")
    say(f"  git commit -am \"migrate {api}\" ; driftpilot accept   # keep it, new baseline")


def undo(base: Path, api: str) -> None:
    provider("/__admin/version", {"api": api, "version": "v1"})
    shop = shop_dir(base)
    if shop.exists():
        git(shop, "checkout", "--", f"tests/test_{api}.py", check=False)
    say(f"Provider '{api}' is back to v1.")


def status(base: Path) -> None:
    try:
        versions = provider("/__admin/versions")
    except (OSError, ValueError):
        say(f"Providers: not running on {ORIGIN} (python -m demo.orderhub serve)")
    else:
        say("Providers: " + ", ".join(f"{k}={v}" for k, v in versions.items()))
    shop = shop_dir(base)
    if shop.exists():
        out = git(shop, "status", "--short", check=False).stdout.strip()
        say(f"App {shop}: " + ("clean" if not out else "\n" + out))
    else:
        say("App: not set up (python -m demo.orderhub setup)")


def serve(port: int) -> None:
    import uvicorn

    from demo.orderhub.provider import app

    say(f"Order Hub providers on http://127.0.0.1:{port}  (Ctrl+C to stop)")
    for incident in INCIDENTS.values():
        say(f"  {incident.url}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


# --------------------------------------------------------------------------- master test


def _cli(shop: Path, env: dict, *args: str, capture: bool = False):
    cmd = [sys.executable, "-m", "driftpilot", "-c", "driftpilot.yaml", *args]
    say(f"\n$ driftpilot {' '.join(args)}")
    return subprocess.run(cmd, cwd=shop, env=env, capture_output=capture, text=True)


def _latest_report(shop: Path) -> dict:
    reports = list((shop / ".driftpilot" / "reports" / "agent").glob("*/report.json"))
    if not reports:
        return {}
    return json.loads(max(reports, key=lambda p: p.stat().st_mtime_ns).read_text("utf-8"))


def master(base: Path, only: list[str], max_actions: int) -> int:
    key = os.environ.get("GROQ_API_KEY") or groq_key_from_repo()
    if not key:
        say("GROQ_API_KEY is not set (environment or the repository .env). Nothing was run.")
        return 2
    distro = wsl_distro()
    if sys.platform == "win32" and not distro:
        say("No WSL Ubuntu distro with Bubblewrap found: the agent's sandbox would be blocked.")
        return 2
    server = None
    if not provider_up():
        say(f"Starting the providers on {ORIGIN}")
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "demo.orderhub.provider:app", "--host",
             "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
            cwd=REPO_ROOT,
        )
        for _ in range(60):
            if provider_up():
                break
            time.sleep(0.25)
        else:
            server.terminate()
            say("The providers did not start.")
            return 2
    env = {**os.environ, "GROQ_API_KEY": key, "PYTHONIOENCODING": "utf-8"}
    if distro:
        env["DRIFTPILOT_WSL_DISTRO"] = distro
    results = []
    try:
        provider("/__admin/reset", {})
        shop = setup(base, force=True, quiet=True)
        say(f"Master test: {len(only)} incidents in {shop}")
        if _cli(shop, env, "snapshot").returncode != 0:
            say("snapshot failed")
            return 2
        for api in only:
            results.append(_incident(base, shop, env, api, max_actions))
    finally:
        if server is not None:
            server.terminate()
            server.wait(timeout=10)
    return _scorecard(base, results)


def _incident(base: Path, shop: Path, env: dict, api: str, max_actions: int) -> dict:
    incident = INCIDENTS[api]
    say("\n" + "=" * 78)
    say(f"INCIDENT {api}: {incident.change}")
    say("=" * 78)
    drift(base, api, quiet=True)
    check = _cli(shop, env, "check").returncode
    started = time.monotonic()
    agent = _cli(
        shop, env, "agent", "run", "--share-with-groq", "--apply",
        "--checks", str(checks_dir(base) / f"test_{api}.py"),
        "--max-actions", str(max_actions),
    ).returncode
    seconds = round(time.monotonic() - started, 1)
    report = _latest_report(shop)
    applied = report.get("applied") or []
    app_ok, app_count, _ = run_unittest(shop)
    held_ok, held_count, held_out = run_unittest(
        shop, {"tests/test_zz_checks.py": incident.checks()}, "test_zz_checks.py"
    )
    status_ = report.get("status", "no report")
    verdict = "repaired" if applied and app_ok and held_ok else "not repaired"
    if status_ == "verified" and not (app_ok and held_ok):
        verdict = "FALSE SUCCESS"
    row = {
        "api": api,
        "check_exit": check,
        "agent_exit": agent,
        "status": status_,
        "reason": report.get("reason", ""),
        "actions": len(report.get("trace", [])),
        "seconds": seconds,
        "changed": report.get("changed", []),
        "applied": applied,
        "app_tests": f"{'pass' if app_ok else 'fail'} ({app_count})",
        "held_out_checks": f"{'pass' if held_ok else 'fail'} ({held_count})",
        "verdict": verdict,
        "job": report.get("job", ""),
    }
    say(f"\n>> {api}: {verdict} | agent {status_} | {row['actions']} actions, {seconds}s")
    if verdict == "repaired":
        git(shop, "add", "-A")
        git(shop, "commit", "-q", "-m", f"agent: migrate the {api} integration")
        _cli(shop, env, "accept", "--api", api)
    else:
        if verdict == "FALSE SUCCESS":
            say(held_out[-1500:])
        git(shop, "checkout", "--", ".", check=False)
        git(shop, "clean", "-fdq", "--", "hub", check=False)
        undo(base, api)
    return row


def _scorecard(base: Path, results: list[dict]) -> int:
    say("\n" + "=" * 78 + "\nSCORECARD\n" + "=" * 78)
    say(f"{'api':<14}{'verdict':<15}{'agent':<14}{'actions':>8}{'secs':>8}  held-out checks")
    for r in results:
        say(
            f"{r['api']:<14}{r['verdict']:<15}{r['status']:<14}{r['actions']:>8}"
            f"{r['seconds']:>8}  {r['held_out_checks']}"
        )
    repaired = sum(r["verdict"] == "repaired" for r in results)
    false = sum(r["verdict"] == "FALSE SUCCESS" for r in results)
    say(f"\n{repaired}/{len(results)} repaired and verified, {false} false successes")
    card = base / "master-scorecard.json"
    write(card, json.dumps({"results": results, "repaired": repaired, "false": false}, indent=2))
    say(f"Scorecard: {card}")
    if false:
        return 3
    return 0 if repaired == len(results) else 1


# --------------------------------------------------------------------------- CLI


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m demo.orderhub", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="workspace folder")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve").add_argument("--port", type=int, default=PORT)
    sub.add_parser("setup").add_argument("--force", action="store_true")
    for name in ("drift", "undo"):
        sub.add_parser(name).add_argument("api", choices=list(INCIDENTS))
    sub.add_parser("status")
    sub.add_parser("reset")
    m = sub.add_parser("master")
    m.add_argument("--only", default=",".join(INCIDENTS), help="comma-separated APIs, in order")
    m.add_argument("--max-actions", type=int, default=24)
    args = parser.parse_args(argv)
    base = args.dir.resolve()
    try:
        if args.command == "serve":
            serve(args.port)
        elif args.command == "setup":
            setup(base, force=args.force)
        elif args.command in ("drift", "undo", "reset"):
            if not provider_up():
                say(f"The providers are not running on {ORIGIN}: python -m demo.orderhub serve")
                return 2
            if args.command == "drift":
                drift(base, args.api)
            elif args.command == "undo":
                undo(base, args.api)
            else:
                provider("/__admin/reset", {})
                say("Every provider is back to v1.")
        elif args.command == "status":
            status(base)
        elif args.command == "master":
            only = [a.strip() for a in args.only.split(",") if a.strip()]
            unknown = sorted(set(only) - set(INCIDENTS))
            if unknown:
                say(f"Unknown API(s): {', '.join(unknown)}")
                return 2
            return master(base, only, args.max_actions)
    except urllib.error.URLError as exc:
        say(f"Provider request failed: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
