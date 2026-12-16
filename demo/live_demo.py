"""Interactive DriftPilot demo: run it, open the page, and click through it.

    python demo/live_demo.py [--port 8800] [--no-browser]

One local server hosts the fake PayFlow API (under /payflow) and the demo page. The page lets
you switch the API between v1, v2 and v3, run the billing app, and run the real DriftPilot
commands against a scratch copy of the app in demo/.live/. Your checkout is never modified.
It listens on 127.0.0.1 only. Stop it with Ctrl+C. Needs the `demo` extra.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from demo.provider.app import create_app  # noqa: E402

DEMO_DIR = Path(__file__).resolve().parent
LIVE_DIR = DEMO_DIR / ".live"
KEY = "demo-key"
STEP_TIMEOUT_S = 120

# What each button runs: (label shown in the log, argv after the interpreter).
ACTIONS: dict[str, tuple[str, list[str]]] = {
    "app": ("python consumer/billing.py", ["consumer/billing.py"]),
    "tests": ("python -m pytest -q consumer", ["-m", "pytest", "-q", "consumer"]),
    "snapshot": ("driftpilot snapshot --force", ["-m", "driftpilot", "snapshot", "--force"]),
    "check": ("driftpilot check", ["-m", "driftpilot", "check"]),
    "dry": ("driftpilot fix --dry-run", ["-m", "driftpilot", "fix", "--dry-run"]),
    "fix": ("driftpilot fix", ["-m", "driftpilot", "fix"]),
    "accept": ("driftpilot accept", ["-m", "driftpilot", "accept"]),
}


class VersionChange(BaseModel):
    version: str


class Live:
    """The scratch workspace, the provider app and a lock that serializes commands."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.provider = create_app("v1")
        self.lock = threading.Lock()
        self.original = (DEMO_DIR / "consumer" / "billing.py").read_text(encoding="utf-8")

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/payflow"

    @property
    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            "PAYFLOW_BASE_URL": self.base_url,
            "PAYFLOW_API_KEY": KEY,
            "PYTHONIOENCODING": "utf-8",
            "COLUMNS": "100",
        }

    def run(self, argv: list[str]) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                [sys.executable, *argv],
                cwd=LIVE_DIR,
                env=self.env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=STEP_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {STEP_TIMEOUT_S} s"
        return proc.returncode, (proc.stdout + proc.stderr).rstrip()

    def cli(self, *args: str) -> tuple[int, str]:
        return self.run(["-m", "driftpilot", "-c", str(LIVE_DIR / "driftpilot.yaml"), *args])

    def reset(self) -> tuple[int, str]:
        """Fresh copy of the app, provider back to v1, baseline recorded."""
        if LIVE_DIR.exists():
            shutil.rmtree(LIVE_DIR, ignore_errors=True)
        shutil.copytree(
            DEMO_DIR / "consumer",
            LIVE_DIR / "consumer",
            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"),
        )
        shutil.copy2(DEMO_DIR / "driftpilot.yaml", LIVE_DIR / "driftpilot.yaml")
        self.provider.state.version = "v1"
        return self.cli("snapshot", "--force")

    def billing(self) -> str:
        path = LIVE_DIR / "consumer" / "billing.py"
        return path.read_text(encoding="utf-8") if path.exists() else self.original

    def changed_lines(self, source: str) -> list[int]:
        """1-based line numbers of ``source`` that differ from the shipped billing.py."""
        old, new = self.original.splitlines(), source.splitlines()
        lines: list[int] = []
        for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old, new).get_opcodes():
            if tag in ("replace", "insert"):
                lines.extend(range(j1 + 1, j2 + 1))
        return lines

    def report_summary(self) -> dict | None:
        path = LIVE_DIR / ".driftpilot" / "reports" / "drift-report.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))["summary"]
        except (OSError, ValueError, KeyError):
            return None

    def state(self) -> dict:
        source = self.billing()
        state_dir = LIVE_DIR / ".driftpilot"
        return {
            "version": self.provider.state.version,
            "source": source,
            "changed": self.changed_lines(source),
            "baseline": (state_dir / "baseline" / "payflow" / "list_invoices.json").exists(),
            "summary": self.report_summary(),
            "api": self.api_samples(),
            "base_url": self.base_url,
        }

    def api_samples(self) -> list[dict]:
        """What the API answers right now: the request the app makes, and for v3 the new one."""
        import urllib.error
        import urllib.request

        def get(path: str, headers: dict[str, str] | None = None) -> dict:
            request = urllib.request.Request(self.base_url + path, headers=headers or {})
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    status, raw = response.status, response.read()
            except urllib.error.HTTPError as error:
                status, raw = error.code, error.read()
            except OSError as error:
                return {"status": 0, "body": str(error)}
            body = json.loads(raw or b"null")
            if isinstance(body, dict) and len(body.get("data", [])) > 1:
                body = {**body, "data": [body["data"][0], f"... {len(body['data']) - 1} more"]}
            return {"status": status, "body": body}

        old = {
            "req": "GET /invoices?page=1&limit=2&api_key=***",
            **get(f"/invoices?page=1&limit=2&api_key={KEY}"),
        }
        if self.provider.state.version != "v3":
            return [old]
        new = {
            "req": "GET /invoices?limit=2   +   Authorization: Bearer ***",
            **get("/invoices?limit=2", {"Authorization": f"Bearer {KEY}"}),
        }
        return [{**old, "note": "what the app sends today"}, {**new, "note": "what v3 accepts"}]


def free_port(preferred: int) -> int:
    for candidate in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return sock.getsockname()[1]
    raise RuntimeError("no free port")


def create_live_app(live: Live) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/payflow", live.provider)

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return PAGE

    @app.get("/api/state")
    def state() -> dict:
        return live.state()

    @app.post("/api/version")
    def version(change: VersionChange) -> dict:
        if change.version not in ("v1", "v2", "v3"):
            raise HTTPException(422, "version must be v1, v2 or v3")
        live.provider.state.version = change.version
        return live.state()

    @app.post("/api/run/{action}")
    def run(action: str) -> dict:
        if action != "reset" and action not in ACTIONS:
            raise HTTPException(404, f"unknown action {action!r}")
        if not live.lock.acquire(blocking=False):
            raise HTTPException(409, "another command is still running")
        try:
            if action == "reset":
                label = "start over (fresh copy, API back to v1, new baseline)"
                code, output = live.reset()
            else:
                label, argv = ACTIONS[action]
                code, output = live.run(argv) if action in ("app", "tests") else live.cli(*argv[2:])
        finally:
            live.lock.release()
        return {"cmd": label, "exit": code, "output": output, "state": live.state()}

    return app


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DriftPilot live demo</title>
<style>
:root{
  /* slate paper, ink, one teal accent; red / amber / green only for status */
  --bg:#f4f6f8;--panel:#fff;--ink:#16202b;--muted:#5b6876;--line:#d9e0e7;--accent:#0b7a75;
  --code:#eef2f5;--ok:#17803d;--okbg:#e1f3e8;--bad:#b42318;--badbg:#fde7e4;--warn:#9a6700;
  --warnbg:#fbf0d2;--hit:#fff4c2;
  --mono:ui-monospace,"Cascadia Mono",Consolas,monospace;--sans:system-ui,"Segoe UI",sans-serif;
  color-scheme:light}
@media (prefers-color-scheme:dark){:root{--bg:#0f161d;--panel:#16202a;--ink:#e6edf3;
  --muted:#93a1b0;--line:#273543;--accent:#3dc4bb;--code:#0f1820;--ok:#4ade80;--okbg:#12301e;
  --bad:#ff7b72;--badbg:#3b1816;--warn:#f0b429;--warnbg:#352a0c;--hit:#3d3510;color-scheme:dark}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 var(--sans)}
header{padding:18px 20px;border-bottom:1px solid var(--line);background:var(--panel)}
h1{font-size:20px;margin:0 0 4px}
header p{margin:0;color:var(--muted);max-width:90ch}
main{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;padding:16px 20px;
  max-width:1400px;margin:0 auto}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px;min-width:0}
.card h2{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:0 0 10px}
.full{grid-column:1/-1}
code,pre{font-family:var(--mono);font-size:12.5px}
pre{margin:0;background:var(--code);border:1px solid var(--line);border-radius:6px;padding:10px;
  overflow:auto;line-height:1.5}
.seg{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
button{font:inherit;font-weight:600;padding:7px 14px;border-radius:6px;border:1px solid var(--line);
  background:var(--panel);color:var(--ink);cursor:pointer}
button:hover:not(:disabled){border-color:var(--accent)}
button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button:disabled{opacity:.5;cursor:wait}
button.on{background:var(--accent);color:var(--bg);border-color:var(--accent)}
button.go{border-color:var(--accent);color:var(--accent)}
.chip{display:inline-block;font-family:var(--mono);font-size:12px;font-weight:600;padding:1px 8px;
  border-radius:999px}
.ok{background:var(--okbg);color:var(--ok)} .bad{background:var(--badbg);color:var(--bad)}
.warn{background:var(--warnbg);color:var(--warn)}
.row{display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin:8px 0 4px}
.src{padding:0}
.ln{display:block;padding:0 10px 0 0;white-space:pre}
.ln i{display:inline-block;width:3.2em;text-align:right;margin-right:12px;color:var(--muted);
  font-style:normal;user-select:none}
.ln.hit{background:var(--hit)}
.log{max-height:520px;overflow:auto;display:flex;flex-direction:column;gap:6px}
.log .entry{border:1px solid var(--line);border-radius:6px;padding:8px}
.hint{margin:0 0 12px;color:var(--muted)} .hint b{color:var(--ink)}
.steps{margin:0;padding-left:20px;color:var(--muted)} .steps li{margin:2px 0}
.muted{color:var(--muted)}
@media (max-width:900px){main{grid-template-columns:1fr}}
</style></head>
<body>
<header>
 <h1>DriftPilot live demo</h1>
 <p>A fake payments API (PayFlow) and a small billing app that calls it. Change what the API does,
 then run DriftPilot and watch it find the break and patch the app. Everything below runs for real
 on a scratch copy of the app in <code>demo/.live/</code>.</p>
</header>
<main>
 <section class="card full">
  <h2>1 &middot; What the API does now</h2>
  <div class="seg">
   <span class="muted">Provider version:</span>
   <button data-v="v1">v1</button><button data-v="v2">v2</button><button data-v="v3">v3</button>
   <span class="muted" id="vnote"></span>
  </div>
 </section>

 <section class="card"><h2>PayFlow API response</h2><div id="api"></div></section>
 <section class="card"><h2>Billing app: <code>consumer/billing.py</code>
   <span class="muted" id="changed"></span></h2><pre class="src" id="src"></pre></section>

 <section class="card full">
  <h2>2 &middot; Run things</h2>
  <p class="hint" id="hint"></p>
  <div class="seg">
   <button data-a="app">Run the app</button>
   <button data-a="tests">Run the app's tests</button>
   <span class="muted">|</span>
   <button data-a="check" class="go">driftpilot check</button>
   <button data-a="dry">fix --dry-run</button>
   <button data-a="fix" class="go">driftpilot fix</button>
   <button data-a="accept">driftpilot accept</button>
   <span class="muted">|</span>
   <button data-a="reset">Start over</button>
  </div>
 </section>

 <section class="card full">
  <h2>Output <span class="muted" id="sum"></span></h2>
  <div class="log" id="log"><p class="muted">Nothing run yet. Try the suggestion above.</p></div>
 </section>

 <section class="card full">
  <h2>A path through it</h2>
  <ol class="steps">
   <li>Provider <b>v1</b>: run the app. It works. (The baseline was recorded when the demo started.)</li>
   <li>Switch to <b>v2</b> (a key is renamed, a type changes). Run the app: it crashes.</li>
   <li><b>driftpilot check</b>: 2 breaking, 2 safe. <b>driftpilot fix</b>: it patches the lines
   highlighted in the source and runs the app's tests. Run the app again: it works. <b>accept</b>.</li>
   <li>Switch to <b>v3</b> (auth and pagination move). <b>check</b>, then <b>fix</b>: the auth
   edit is tried, the tests fail on the paging loop, and everything is rolled back.</li>
  </ol>
 </section>
</main>
<script>
const $ = (s) => document.querySelector(s);
const esc = (t) => String(t).replace(/[&<>"]/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const NOTES = {
  v1: "amount, number as a string, ?api_key=, ?page= + has_more",
  v2: "amount becomes amount_due, number becomes an int, memo dropped, currency added",
  v3: "auth moves to an Authorization: Bearer header; pagination moves to cursor / next_cursor",
};
let busy = false, last = null;

function render(state) {
  document.querySelectorAll("[data-v]").forEach((b) => b.classList.toggle("on", b.dataset.v === state.version));
  $("#vnote").textContent = NOTES[state.version];
  $("#api").innerHTML = state.api.map((a) =>
    `<div class="row"><code>${esc(a.req)}</code><span class="chip ${a.status >= 200 && a.status < 300 ? "ok" : "bad"}">${a.status}</span></div>` +
    (a.note ? `<div class="muted" style="margin-bottom:4px">${esc(a.note)}</div>` : "") +
    `<pre>${esc(JSON.stringify(a.body, null, 2))}</pre>`).join("");
  const hit = new Set(state.changed);
  $("#src").innerHTML = state.source.split("\n").map((t, i) =>
    `<span class="ln${hit.has(i + 1) ? " hit" : ""}"><i>${i + 1}</i>${esc(t) || " "}</span>`).join("");
  $("#changed").textContent = state.changed.length ? `(${state.changed.length} line${state.changed.length > 1 ? "s" : ""} patched by DriftPilot, highlighted)` : "";
  const s = state.summary;
  $("#sum").innerHTML = s ? `last check: <span class="chip bad">${s.breaking} breaking</span> <span class="chip warn">${s.risky} risky</span> <span class="chip ok">${s.safe} safe</span>` : "";
  last = state; hint(state);
}

function hint(state) {
  const patched = state.changed.length > 0, v = state.version;
  let h;
  if (v === "v1") h = "The API is on v1, the version the baseline was taken from. <b>Run the app</b>, then switch to <b>v2</b>.";
  else if (v === "v2" && !patched) h = "The API changed to v2. <b>Run the app</b> to see it break, then <b>driftpilot check</b>.";
  else if (v === "v2") h = "The app is patched. <b>Run the app</b> again, <b>check</b> to confirm it is clean, then <b>accept</b> v2 as the new baseline.";
  else h = "The API is on v3. Run <b>check</b>, then <b>fix</b> to see an automatic fix that cannot be kept, and a rollback.";
  $("#hint").innerHTML = "Suggestion: " + h;
}

function log(res) {
  const ok = res.exit === 0, expectedOne = /check/.test(res.cmd) && res.exit === 1;
  const kind = ok ? "ok" : expectedOne ? "warn" : "bad";
  const el = document.createElement("div");
  el.className = "entry";
  el.innerHTML = `<div class="row"><code>$ ${esc(res.cmd)}</code><span class="chip ${kind}">exit ${res.exit}</span></div><pre>${esc(res.output || "(no output)")}</pre>`;
  const box = $("#log");
  if (box.querySelector("p")) box.innerHTML = "";
  box.prepend(el);
}

async function call(url, opts) {
  const r = await fetch(url, opts);
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r.json();
}
function lock(on) { busy = on; document.querySelectorAll("button").forEach((b) => (b.disabled = on)); }

document.querySelectorAll("[data-v]").forEach((b) => b.addEventListener("click", async () => {
  if (busy) return; lock(true);
  try { render(await call("/api/version", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({version: b.dataset.v})})); }
  catch (e) { alert(e.message); } finally { lock(false); }
}));
document.querySelectorAll("[data-a]").forEach((b) => b.addEventListener("click", async () => {
  if (busy) return; lock(true);
  const label = b.textContent; b.textContent = "running...";
  try { const res = await call("/api/run/" + b.dataset.a, {method: "POST"}); log(res); render(res.state); }
  catch (e) { log({cmd: label, exit: 1, output: e.message}); } finally { b.textContent = label; lock(false); }
}));
call("/api/state").then(render);
</script></body></html>
"""


def main() -> int:
    global LIVE_DIR
    parser = argparse.ArgumentParser(description="Interactive DriftPilot demo (local web page).")
    parser.add_argument("--port", type=int, default=8800, help="port (default 8800; a free one if busy)")
    parser.add_argument("--no-browser", action="store_true", help="do not open the page")
    parser.add_argument("--workdir", type=Path, default=LIVE_DIR,
                        help="scratch copy of the app (default demo/.live; deleted on exit)")
    args = parser.parse_args()
    LIVE_DIR = args.workdir.resolve()

    port = free_port(args.port)
    live = Live(port)
    os.environ["PAYFLOW_API_KEY"] = KEY  # the in-process provider reads it on each request
    url = f"http://127.0.0.1:{port}/"
    print(f"DriftPilot live demo: {url}   (Ctrl+C to stop)", flush=True)

    server = uvicorn.Server(
        uvicorn.Config(create_live_app(live), host="127.0.0.1", port=port, log_level="warning")
    )

    def start_up() -> None:
        while not server.started:
            threading.Event().wait(0.05)
        code, output = live.reset()
        print(f"baseline recorded (snapshot exit {code})", flush=True)
        if code != 0:
            print(output, flush=True)
        if not args.no_browser:
            webbrowser.open(url)

    threading.Thread(target=start_up, daemon=True).start()
    try:
        server.run()
    finally:
        shutil.rmtree(LIVE_DIR, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
