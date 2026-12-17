"""Run with python -m demo.dashboard.server."""
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from driftpilot.credentials import groq_key

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


def parse(lines: list[str]) -> dict:
    """Expose only displayable demo evidence, never raw subprocess logs."""
    data = {"checks": 0, "versions": {}, "step": "Starting ParcelHub"}
    capture = ""
    version = None
    for line in lines:
        if re.match(r"^v[123]: ", line):
            version = line[:2]
            stage = {"checks": [], "board": [], "patch": [], "summaries": [], "error": ""}
            data["versions"][version] = stage
            data["step"] = "Switching to " + version
            capture = ""
        elif not version:
            continue
        elif line.startswith("$ "):
            data["step"] = line[2:]
            capture = "board" if line == "$ ShipDesk" else ""
        elif line.startswith("    -> exit"):
            capture = ""
        elif line.startswith("    [ok] "):
            stage["checks"].append(line[9:])
            data["checks"] += 1
        elif line.startswith("    [FAIL] "):
            data["failure"] = line[11:]
        elif line.startswith("    Summary:"):
            stage["summaries"].append([int(x) for x in re.findall(r"\d+", line)])
        elif line == "Unverified proposal:":
            stage["unverified"] = True
            capture = "patch"
        elif line == "End of proposal":
            capture = ""
        elif line.startswith("diff --git "):
            capture = "patch"
        elif capture == "patch" and line.startswith(("+", "-", "@@", " ")):
            stage["patch"].append(line)
        elif capture == "board" and line.startswith("    "):
            stage["board"].append(line[4:])
        elif "KeyError: 'weight_kg'" in line:
            stage["error"] = "KeyError: 'weight_kg'"
        elif "401 Unauthorized" in line:
            stage["error"] = "401 Unauthorized"
        elif "cannot reach Groq" in line:
            data["reason"] = "Groq connection failed"
        elif "Groq rejected the API key" in line:
            data["reason"] = "Groq rejected the API key"
        elif "Groq answered HTTP" in line:
            match = re.search(r"Groq answered HTTP \d+", line)
            if match:
                data["reason"] = match.group()
        elif line.startswith("    remains "):
            for marker, reason in (
                ("LLM request failed", "Model request failed"),
                ("LLM unavailable", "Model unavailable"),
                ("proposal rejected", "Proposed function failed validation"),
                ("verify command failed", "ShipDesk tests rejected the patch"),
                ("fresh scan", "Drift remained after the proposed change"),
            ):
                if marker in line:
                    data.setdefault("reason", reason)
        elif line.startswith("    Output of the verify"):
            data.setdefault("reason", "ShipDesk tests rejected the patch")
        elif line.startswith("    What the re-scan"):
            data.setdefault("reason", "Drift remained after the proposed change")
        elif re.match(r"^All \d+ checks passed:", line):
            data["complete"] = True
    return data


class Run:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = None

    def start(self):
        with self.lock:
            if self.state and self.state["running"]:
                raise HTTPException(409, "A demo is already running.")
            key = groq_key(ROOT)
            if not key:
                raise HTTPException(400, "Add GROQ_API_KEY to the project .env first.")
            self.state = {**parse([]), "running": True}
            threading.Thread(target=self.execute, args=(key,), daemon=True).start()

    def execute(self, key):
        lines = []
        try:
            env = dict(os.environ, PYTHONIOENCODING="utf-8", GROQ_API_KEY=key)
            with subprocess.Popen(
                [sys.executable, "-u", "-m", "demo.dashboard.server", "--worker"],
                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            ) as process:
                for line in process.stdout:
                    lines.append(line.rstrip("\r\n").replace(key, "[redacted]"))
                    self.state = {**parse(lines), "running": True}
            if process.returncode == 0 and self.state.get("complete"):
                self.state = {**self.state, "running": False, "step": "Verified"}
                return
        except OSError:
            pass
        self.state = {**self.state, "running": False, "complete": False,
                      "step": self.state.get("reason", self.state.get("failure", "Run stopped"))}


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
run = Run()


@app.middleware("http")
async def protect(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
    )
    return response


@app.get("/")
def home():
    return FileResponse(HERE / "index.html")


@app.get("/state")
def state():
    return {"live": run.state, "configured": bool(groq_key(ROOT))}


@app.post("/run")
def start(request: Request):
    if (request.headers.get("origin") != str(request.base_url).rstrip("/")
            or request.headers.get("x-driftpilot") != "shipdesk"):
        raise HTTPException(403, "Use the local dashboard to start a run.")
    run.start()
    return {"started": True}


@app.get("/{asset}")
def file(asset: str):
    if asset not in {"dashboard.js", "dashboard.css", "recording.json"}:
        raise HTTPException(404)
    return FileResponse(HERE / asset)


def worker():
    from demo.agentic import run_agentic_demo as demo

    with tempfile.TemporaryDirectory(prefix="shipdesk-") as folder:
        demo.WORK_DIR = Path(folder) / "project"
        sys.argv = [sys.argv[0]]
        return demo.main()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        sys.exit(worker())
    uvicorn.run(app, host="127.0.0.1", port=8790, access_log=False)
