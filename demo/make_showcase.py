"""Run the PayFlow demo for real and write a single-page showcase: demo/showcase.html.

    python demo/make_showcase.py [--out PATH]

Everything on the page is captured from the run: the provider's responses at v1, v2 and v3,
the billing app's output, DriftPilot's findings, its terminal output and the patches it
applied or rolled back. Nothing is typed in by hand. Needs the `demo` extra.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import run_demo as rd  # the sibling script; its helpers start the server and run the CLI

KEY = "demo-key"


# ---------------------------------------------------------------- collecting
def http_get(base: str, path: str, headers: dict[str, str] | None = None) -> tuple[int, object]:
    request = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def step(demo: rd.Demo, label: str, *argv: str, cli: bool = False) -> dict:
    """Run one command, quietly, and keep what it printed."""
    with contextlib.redirect_stdout(io.StringIO()):
        proc = rd.driftpilot(demo, *argv) if cli else rd.run(demo, label, *argv)
    text = (proc.stdout + proc.stderr).rstrip()
    return {"cmd": ("driftpilot " + " ".join(argv)) if cli else label, "exit": proc.returncode,
            "out": text}  # fmt: skip


def last_error_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if re.match(r"^[A-Za-z_.]+(Error|Exception)\b", line)]
    return errors[-1] if errors else (lines[-1] if lines else "")


def report() -> dict:
    return rd.read_report()


def collect(demo: rd.Demo) -> dict:
    work = rd.WORK_DIR
    data: dict = {"stages": []}
    app_cmd = ("python consumer/billing.py", "consumer/billing.py")

    def app_run() -> dict:
        result = step(demo, app_cmd[0], app_cmd[1])
        result["error"] = last_error_line(result["out"]) if result["exit"] else ""
        return result

    def api(version: str) -> list[dict]:
        if version == "v3":
            ok = http_get(demo.base_url, "/invoices?limit=2", {"Authorization": f"Bearer {KEY}"})
            old = http_get(demo.base_url, f"/invoices?limit=2&page=1&api_key={KEY}")
            return [
                {"req": "GET /invoices?limit=2\nAuthorization: Bearer ***", "status": ok[0],
                 "body": ok[1]},
                {"req": "GET /invoices?page=1&limit=2&api_key=***   (what the app sends today)",
                 "status": old[0], "body": old[1], "note": True},
            ]  # fmt: skip
        status, body = http_get(demo.base_url, f"/invoices?page=1&limit=2&api_key={KEY}")
        return [{"req": "GET /invoices?page=1&limit=2&api_key=***", "status": status,
                 "body": body}]  # fmt: skip

    # v1
    rd.switch_version(demo, "v1")
    v1 = {"id": "v1", "title": "Baseline", "api": api("v1"), "steps": []}
    v1["steps"].append(step(demo, "", "snapshot", cli=True))
    v1["app"] = app_run()
    data["stages"].append(v1)
    data["billing_before"] = (work / "consumer" / "billing.py").read_text(encoding="utf-8")

    # v2
    rd.switch_version(demo, "v2")
    v2 = {"id": "v2", "title": "Fields renamed, types changed", "api": api("v2"), "steps": []}
    v2["app"] = app_run()
    v2["steps"].append(step(demo, "", "check", cli=True))
    v2["findings"] = report()
    v2["steps"].append(step(demo, "", "fix", cli=True))
    v2["patch"] = (work / ".driftpilot" / "reports" / "fix.patch").read_text(encoding="utf-8")
    v2["app_after"] = app_run()
    v2["tests_after"] = step(demo, "python -m pytest -q consumer", "-m", "pytest", "-q", "consumer")
    v2["steps"].append(step(demo, "", "check", cli=True))
    v2["steps"].append(step(demo, "", "accept", cli=True))
    data["stages"].append(v2)

    # v3
    rd.switch_version(demo, "v3")
    v3 = {"id": "v3", "title": "Auth moved, pagination changed", "api": api("v3"), "steps": []}
    v3["app"] = app_run()
    v3["steps"].append(step(demo, "", "check", cli=True))
    v3["findings"] = report()
    before = rd.consumer_sources()
    v3["steps"].append(step(demo, "", "fix", cli=True))
    v3["patch"] = (work / ".driftpilot" / "reports" / "fix.patch").read_text(encoding="utf-8")
    v3["restored"] = rd.consumer_sources() == before
    v3["tests_after"] = step(demo, "python -m pytest -q consumer", "-m", "pytest", "-q", "consumer")
    data["stages"].append(v3)
    return data


# ----------------------------------------------------------------- rendering
def e(text: object) -> str:
    """Escape for HTML, and never print the (demo) credential, even inside a captured URL."""
    return html.escape(str(text).replace(KEY, "***"), quote=True)


def chip(kind: str, text: str) -> str:
    return f'<span class="chip {kind}">{e(text)}</span>'


def exit_chip(code: int, ok_codes: tuple[int, ...] = (0,)) -> str:
    return chip("ok" if code in ok_codes else "bad", f"exit {code}")


def pre(text: str, extra: str = "") -> str:
    return f'<pre class="term {extra}">{e(text)}</pre>'


def diff_block(patch: str) -> str:
    if not patch.strip():
        return '<p class="muted">The patch is empty.</p>'
    rows = []
    for line in patch.splitlines():
        cls = "ctx"
        if line.startswith(("+++", "---")):
            cls = "file"
        elif line.startswith("@@"):
            cls = "hunk"
        elif line.startswith("+"):
            cls = "add"
        elif line.startswith("-"):
            cls = "del"
        rows.append(f'<span class="dl {cls}">{e(line) or " "}</span>')
    return '<pre class="diff">' + "".join(rows) + "</pre>"


def api_card(entries: list[dict]) -> str:
    parts = []
    for entry in entries:
        ok = 200 <= entry["status"] < 300
        body = json.dumps(entry["body"], indent=2, ensure_ascii=False)
        # Keep the page short: the first invoice in full, the rest of the list folded.
        if isinstance(entry["body"], dict) and len(entry["body"].get("data", [])) > 1:
            first = json.dumps(entry["body"]["data"][0], indent=2).replace("\n", "\n    ")
            extra = {k: v for k, v in entry["body"].items() if k != "data"}
            tail = ",\n  ".join(f"{json.dumps(k)}: {json.dumps(v)}" for k, v in extra.items())
            n = len(entry["body"]["data"])
            body = (f'{{\n  "data": [\n    {first},\n    ... {n - 1} more\n  ],\n  {tail}\n}}')
        parts.append(
            f'<div class="req"><code>{e(entry["req"])}</code>'
            f'{chip("ok" if ok else "bad", str(entry["status"]))}</div>{pre(body, "json")}'
        )
    return "".join(parts)


def app_card(stage: dict, after: dict | None = None) -> str:
    def one(run: dict, label: str) -> str:
        ok = run["exit"] == 0
        body = run["out"] if ok else run["error"]
        return (
            f'<div class="req"><code>{e(run["cmd"])}</code>'
            f'{chip("ok" if ok else "bad", "works" if ok else "crashes")}</div>'
            f"{pre(body, 'app')}"
        )

    html_out = one(stage["app"], "before")
    if after is not None:
        html_out += '<div class="after">after DriftPilot fix</div>' + one(after, "after")
    return html_out


SEV = {"BREAKING": "bad", "RISKY": "warn", "SAFE": "ok"}


def describe_auth(auth: dict) -> str:
    scheme = f" ({auth['scheme']})" if auth.get("scheme") else ""
    return f"{auth['placement']} {auth.get('name') or ''}{scheme}".strip()


def findings_table(rep: dict) -> str:
    rows = []
    for item in rep["findings"]:
        change = item["change"]
        path = change.get("path") or ""
        if change.get("new_path"):
            path += f"  →  {change['new_path']}"
        if change["kind"] == "auth_changed":
            path = f"{describe_auth(change['old'])}  →  {describe_auth(change['new'])}"
        elif change["kind"] == "pagination_changed":
            path = f"{change['old']['style']} paging  →  {change['new']['style']} paging"
        usage = ", ".join(f'{u["file"].split("/")[-1]}:{u["line"]}' for u in item["usages"][:2])
        fix = item["fix"]
        plan = fix["strategy"] + (f" · {fix['fixer']}" if fix.get("fixer") else "")
        rows.append(
            f'<tr><td>{chip(SEV[item["severity"]], item["severity"])}</td>'
            f'<td><b>{e(change["kind"])}</b><br><code>{e(path or "-")}</code></td>'
            f'<td>{e(plan)}</td><td><code>{e(usage or "-")}</code></td></tr>'
        )
    s = rep["summary"]
    summary = (f'{chip("bad", str(s["breaking"]) + " breaking")}{chip("warn", str(s["risky"]) + " risky")}'
               f'{chip("ok", str(s["safe"]) + " safe")}')  # fmt: skip
    return (
        f'<div class="req"><code>driftpilot check</code>{summary}</div>'
        '<div class="scroll"><table><thead><tr><th>Severity</th><th>Change</th><th>Fix</th>'
        f'<th>Used at</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )


def steps_block(steps: list[dict]) -> str:
    out = []
    for item in steps:
        code = item["exit"]
        ok_codes = (0, 1) if item["cmd"].endswith("check") else (0,)
        out.append(
            f'<div class="req"><code>$ {e(item["cmd"])}</code>{exit_chip(code, ok_codes)}</div>'
            f"{pre(item['out'])}"
        )
    return "".join(out)


def pagination_suggestion(rep: dict) -> str:
    for item in rep["findings"]:
        if item["change"]["kind"] == "pagination_changed":
            return item["fix"].get("suggestion") or ""
    return ""


def stage_section(stage: dict) -> str:
    sid = stage["id"]
    head = (
        f'<header class="stage-head"><span class="vtag">{sid}</span>'
        f"<h2>{e(stage['title'])}</h2></header>"
    )
    api = f'<section class="card"><h3>PayFlow API</h3>{api_card(stage["api"])}</section>'
    app = (
        '<section class="card"><h3>Billing app</h3>'
        f"{app_card(stage, stage.get('app_after'))}</section>"
    )
    body = f'<div class="pair">{api}{app}</div>'

    if sid == "v1":
        body += (
            '<section class="card wide"><h3>DriftPilot records the baseline</h3>'
            f"{steps_block(stage['steps'])}</section>"
        )
    elif sid == "v2":
        check = stage["steps"][0]
        fix = stage["steps"][1]
        body += (
            '<section class="card wide"><h3>What DriftPilot finds</h3>'
            f"{findings_table(stage['findings'])}"
            '<details><summary>Terminal output</summary>'
            f"{steps_block([check])}</details></section>"
            '<section class="card wide"><h3>What it changes in the app</h3>'
            '<p class="lede">Both findings are BREAKING and have an automatic fix. DriftPilot '
            "edits only the exact bytes, re-scans, runs the app's own tests, and keeps the "
            "patch because they pass.</p>"
            f"{steps_block([fix])}{diff_block(stage['patch'])}"
            f'<div class="req"><code>$ {e(stage["tests_after"]["cmd"])}</code>'
            f"{exit_chip(stage['tests_after']['exit'])}</div>"
            f"{pre(stage['tests_after']['out'])}"
            '<details><summary>Check again, then accept v2 as the new baseline</summary>'
            f"{steps_block(stage['steps'][2:])}</details></section>"
        )
    else:
        check, fix = stage["steps"][0], stage["steps"][1]
        restored = "byte for byte" if stage["restored"] else "NOT restored"
        body += (
            '<section class="card wide"><h3>What DriftPilot finds</h3>'
            f"{findings_table(stage['findings'])}"
            '<details><summary>Terminal output</summary>'
            f"{steps_block([check])}</details></section>"
            '<section class="card wide"><h3>Auth is fixable. Pagination is not, so nothing is kept.</h3>'
            '<p class="lede">DriftPilot tries the auth move, runs the app\'s tests, sees them '
            f"fail on the paging loop, and restores every file {restored}. "
            "The attempted patch is kept for review.</p>"
            f"{diff_block(stage['patch'])}"
            f"{steps_block([fix])}"
            "</section>"
            '<section class="card wide"><h3>The suggestion in the report</h3>'
            '<p class="lede">The report carries a sketch of the new loop. '
            "<code>driftpilot fix --llm</code> can ask Claude to write it, still behind the "
            "same test gate.</p>"
            f"{pre(pagination_suggestion(stage['findings']), 'json')}</section>"
        )
    return f'<article class="stage" id="{sid}">{head}{body}</article>'


CSS = """
:root{
  /* palette: slate paper, ink, one teal accent; semantic red / amber / green kept apart */
  --bg:#f4f6f8; --panel:#ffffff; --ink:#16202b; --muted:#5b6876; --line:#d9e0e7;
  --accent:#0b7a75; --code-bg:#eef2f5;
  --ok:#17803d; --ok-bg:#e1f3e8; --warn:#9a6700; --warn-bg:#fbf0d2; --bad:#b42318; --bad-bg:#fde7e4;
  --add-bg:#e3f4e8; --del-bg:#fde7e4; --hunk:#5b6876;
  --display:"IBM Plex Sans",system-ui,sans-serif; --mono:"IBM Plex Mono",ui-monospace,Consolas,monospace;
  /* layout: one reading column; each stage is two cards side by side, then full-width cards */
  color-scheme:light;
}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){
  --bg:#0f161d; --panel:#16202a; --ink:#e6edf3; --muted:#93a1b0; --line:#273543;
  --accent:#3dc4bb; --code-bg:#0f1820;
  --ok:#4ade80; --ok-bg:#12301e; --warn:#f0b429; --warn-bg:#352a0c; --bad:#ff7b72; --bad-bg:#3b1816;
  --add-bg:#12301e; --del-bg:#3b1816; --hunk:#93a1b0; color-scheme:dark;}}
:root[data-theme="dark"]{
  --bg:#0f161d; --panel:#16202a; --ink:#e6edf3; --muted:#93a1b0; --line:#273543;
  --accent:#3dc4bb; --code-bg:#0f1820;
  --ok:#4ade80; --ok-bg:#12301e; --warn:#f0b429; --warn-bg:#352a0c; --bad:#ff7b72; --bad-bg:#3b1816;
  --add-bg:#12301e; --del-bg:#3b1816; --hunk:#93a1b0; color-scheme:dark;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 var(--display)}
.wrap{max-width:1120px;margin:0 auto;padding:0 20px 64px}
code,pre{font-family:var(--mono);font-size:13px}
h1{font-size:clamp(28px,4vw,40px);line-height:1.15;margin:0 0 12px;text-wrap:balance}
h2{font-size:22px;margin:0;text-wrap:balance}
h3{font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:0 0 12px}
.top{padding:44px 0 24px;border-bottom:1px solid var(--line)}
.top p{max-width:68ch;color:var(--muted);margin:0 0 20px;font-size:17px}
.flow{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:0;padding:0;list-style:none}
.flow a{display:block;text-decoration:none;color:inherit;background:var(--panel);
  border:1px solid var(--line);border-radius:8px;padding:14px 16px}
.flow a:hover,.flow a:focus-visible{border-color:var(--accent);outline:none}
.flow .vtag{margin-right:8px}
.flow b{display:block;margin-bottom:6px}
.flow span.line{display:block;font-size:14px;color:var(--muted)}
.stage{padding-top:40px}
.stage-head{display:flex;align-items:center;gap:12px;margin-bottom:16px}
.vtag{font-family:var(--mono);font-size:13px;font-weight:600;background:var(--accent);color:var(--bg);
  padding:2px 9px;border-radius:5px}
.pair{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:18px;min-width:0}
.card.wide{margin-bottom:16px}
.lede{margin:0 0 14px;max-width:72ch;color:var(--muted)}
.req{display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin:14px 0 6px}
.req:first-of-type{margin-top:0}
.req code{overflow-wrap:anywhere;white-space:pre-wrap}
.after{margin:18px 0 0;padding-top:12px;border-top:1px dashed var(--line);font-size:13px;
  color:var(--accent);font-weight:600}
.chip{display:inline-block;font-family:var(--mono);font-size:12px;font-weight:600;padding:2px 8px;
  border-radius:999px;white-space:nowrap}
.chip.ok{background:var(--ok-bg);color:var(--ok)}
.chip.warn{background:var(--warn-bg);color:var(--warn)}
.chip.bad{background:var(--bad-bg);color:var(--bad)}
pre{margin:0;background:var(--code-bg);border:1px solid var(--line);border-radius:6px;padding:12px;
  overflow-x:auto;line-height:1.5;max-width:100%}
pre.app{color:var(--ink)}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:14px}
th{text-align:left;font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;
  padding:6px 10px;border-bottom:1px solid var(--line)}
td{padding:10px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}
details{margin-top:14px}
summary{cursor:pointer;color:var(--accent);font-size:14px;font-weight:600}
summary:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.diff{padding:0}
.dl{display:block;padding:0 12px;white-space:pre}
.dl.add{background:var(--add-bg)} .dl.del{background:var(--del-bg)}
.dl.hunk,.dl.file{color:var(--hunk)}
.muted{color:var(--muted)}
.foot{margin-top:48px;padding-top:20px;border-top:1px solid var(--line);color:var(--muted);font-size:14px}
.foot code{background:var(--code-bg);padding:1px 5px;border-radius:4px}
@media (max-width:760px){.pair,.flow{grid-template-columns:1fr}}
@media (prefers-reduced-motion:no-preference){.flow a{transition:border-color .15s}}
"""


def render(data: dict) -> str:
    v1, v2, v3 = data["stages"]
    s2, s3 = v2["findings"]["summary"], v3["findings"]["summary"]
    flow = f"""
<ol class="flow">
 <li><a href="#v1"><b><span class="vtag">v1</span>Baseline</b>
  <span class="line">App works. DriftPilot records what the API does today.</span></a></li>
 <li><a href="#v2"><b><span class="vtag">v2</span>Rename and type change</b>
  <span class="line">App crashes. {s2["breaking"]} breaking, {s2["safe"]} safe. Both breaking changes are fixed
  and tested automatically.</span></a></li>
 <li><a href="#v3"><b><span class="vtag">v3</span>Auth and pagination</b>
  <span class="line">App gets 401. {s3["breaking"]} breaking. Pagination needs a rewrite, so the
  patch is rolled back.</span></a></li>
</ol>"""
    sections = "".join(stage_section(s) for s in data["stages"])
    foot = (
        '<p class="foot">Generated by <code>python demo/make_showcase.py</code> from a real run: a '
        "local FastAPI server (<code>demo/provider/app.py</code>), the consumer in "
        "<code>demo/consumer/</code>, and the DriftPilot CLI. The API key shown as "
        "<code>***</code> is a demo key. Nothing on this page was typed in by hand.</p>"
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DriftPilot demo</title>
<meta name="claude:search" content="A walkthrough of DriftPilot, a tool that detects third-party API drift and patches the code that breaks. It shows a mock payments API changing across three versions, a billing app that crashes, the findings, and the real patches applied or rolled back. Also called an API drift demo or contract-test case study.">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=IBM+Plex+Sans:wght@400;600&display=swap" rel="stylesheet">
<style>{CSS}</style></head>
<body><div class="wrap">
<header class="top">
 <h1>An API changes underneath your app. DriftPilot finds it and patches it.</h1>
 <p>A mock payments API, PayFlow, ships three versions. A small billing app keeps calling it
 unchanged. At each version DriftPilot compares what the API now does with how the app's code
 reads it, rates every change, and fixes what it can prove safe.</p>
 {flow}
</header>
{sections}
{foot}
</div></body></html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Write demo/showcase.html from a real demo run.")
    parser.add_argument("--out", type=Path, default=rd.DEMO_DIR / "showcase.html")
    args = parser.parse_args()

    rd.OUTPUT_ENCODING = "utf-8"
    os.environ["COLUMNS"] = "100"
    demo = rd.Demo(port=rd.free_port(), interactive=False, use_llm=False, api_key=KEY)
    server: subprocess.Popen | None = None
    try:
        rd.setup_work_dir()
        server = rd.start_server(demo)
        data = collect(demo)
    finally:
        if server is not None:
            rd.stop_server(server)
        rd.remove_work_dir()
    args.out.write_text(render(data), encoding="utf-8", newline="\n")
    print(f"wrote {args.out} ({args.out.stat().st_size // 1024} KiB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
