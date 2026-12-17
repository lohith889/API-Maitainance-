# DriftPilot

**Find third-party API changes that will break your code, before production does, and patch the simple ones automatically.**

[Application setup](docs/application-setup.md) | [Agent progress and pending work](docs/agent-progress.md) | [Monitoring handoff](docs/pre-agent-handoff.md) | [Master roadmap](plan.md)

The repository agent is an opt-in preview for Python. The [freight evaluation](docs/evaluations/freight.md) documents its live verification results and limitations. The original ShipDesk demonstration is a separate workflow.

---

## Why

Modern apps depend on many APIs you don't control: payments, messaging, banking, source hosting, internal microservices. When a provider ships a new version, it might:

- **rename a response key** (`amount` → `amount_due`)
- **change a field's type** (`"1001"` → `1001`)
- **move the auth token** from a query parameter to a header
- **change pagination** (`?page=2` + `has_more` → `?cursor=…` + `next_cursor`)

None of this touches your repository. Your lockfile, your SDK version and your request URLs all stay the same. Dependabot and similar tools only watch package versions, so they have nothing to report. Teams usually find out when webhooks start failing or error rates spike.

DriftPilot watches **how the APIs you call actually behave**, not their version numbers. It checks every change against **the code that reads those responses**, so it can tell you which changes break you, which might, and which don't matter.

## What it does

| Step | Command | What happens |
|---|---|---|
| 1. Snapshot | `driftpilot snapshot` | Sends safe canary requests to each configured endpoint and records a **contract**: every response field path with its types and how often it appears, the status code, where auth goes, and how pagination works. |
| 2. Scan | `driftpilot scan` | Parses your Python source (nothing is run) to find where each endpoint is called, which response fields the code reads, and **how** it uses them (`"INV-" + n`, `n * 2`, `f"{n}"`, `n == "paid"`). |
| 3. Check | `driftpilot check` | Probes again, diffs the live behaviour against the baseline, and rates each change **BREAKING**, **RISKY** or **SAFE** for *your* code. Writes a Markdown and a JSON report and exits non-zero for CI. |
| 4. Fix | `driftpilot fix` | Applies mechanical fixes (rename a key, convert a type, move auth), runs your tests, and keeps the patch **only if they pass**. Pagination changes get a suggested patch. Optionally, Claude drafts fixes for the rest, behind the same test gate. |
| 5. Accept | `driftpilot accept` | Once your code handles the new behaviour, makes the observed contract the new baseline and archives the old one. |
| Runtime | `instrument(client)` | An optional `httpx` hook spots drift in real traffic and logs it. It never raises and never records payload values. |

Severity is about your code, not the API:

- **BREAKING**: your code will fail. It reads a field that was removed or renamed, concatenates a field that is now an int, or still sends auth where the provider no longer accepts it.
- **RISKY**: it might misbehave, or DriftPilot can't prove it's safe. Examples: a field became nullable, `.get()` will now return `None`, or a usage couldn't be traced.
- **SAFE**: nothing in your code touches the change.

Example output (the demo provider after it moves from v1 to v2):

```text
$ driftpilot check
payflow.list_invoices
┌──────────┬─────────────────────────────┬─────────────────────────────┬────────────────────────┐
│ Severity │ Change                      │ Fix                         │ Used at                │
├──────────┼─────────────────────────────┼─────────────────────────────┼────────────────────────┤
│ BREAKING │ field_renamed               │ auto / rename_key           │ consumer/billing.py:31 │
│          │ $.data[].amount →           │ Rename the key amount ->    │                        │
│          │ $.data[].amount_due         │ amount_due at 1 place.      │                        │
│          │ int → int                   │                             │                        │
│ BREAKING │ type_changed                │ auto / type_coerce          │ consumer/billing.py:36 │
│          │ $.data[].number             │ Field number changed type   │                        │
│          │ str → int                   │ (str -> int): wrap the      │                        │
│          │                             │ reads that need it in a     │                        │
│          │                             │ conversion.                 │                        │
│ SAFE     │ field_added                 │ none                        │                        │
│          │ $.data[].currency           │ New field; nothing in your  │                        │
│          │ str                         │ code depends on it.         │                        │
│ SAFE     │ field_removed               │ none                        │                        │
│          │ $.data[].memo               │ No code reads this field.   │                        │
│          │ str                         │                             │                        │
└──────────┴─────────────────────────────┴─────────────────────────────┴────────────────────────┘
Summary: 2 breaking, 0 risky, 2 safe
Report: .driftpilot/reports/drift-report.md
```

`check` exits 1 here (`--fail-on breaking` is the default) and also writes `drift-report.md` (written to work as a pull request body) and `drift-report.json`.

## How it works

```text
                  driftpilot.yaml
                        │
          ┌─────────────┴──────────────┐
          ▼                            ▼
     ┌─────────┐                  ┌─────────┐
     │  probe  │ live contract    │  usage  │ call sites, field reads,
     └────┬────┘                  └────┬────┘ auth & pagination sites
          ▼                            │
     ┌─────────┐   changes   ┌─────────▼──┐  findings  ┌────────┐
     │  diff   ├────────────►│  classify  ├───────────►│ report │ terminal · .md · .json
     └────▲────┘             └─────┬──────┘            └────────┘
          │                        ▼
   baseline contract          ┌─────────┐  edits  ┌──────────────┐
   (.driftpilot/baseline)     │   fix   ├────────►│  your tests  ├──► keep, or roll back
                              └─────────┘         └──────────────┘

   runtime:  instrument(httpx.Client) ──► .driftpilot/events.jsonl ──► check --events
```

Key ideas:

- **Contracts are inferred, not written by hand.** You don't need an OpenAPI spec. A shape maps each field path to its observed types, how often it's present, and a few **hashed** example values, for example `$.data[].amount → {int: 5}, presence 1.0`.
- **Rename detection.** If one key disappears and another appears in the same object with the same type and matching hashed values (or a similar name), DriftPilot reports a rename with a confidence score. It does not report an unrelated removal and addition.
- **Context decides severity.** `number` changing from `str` to `int` is SAFE in `f"INV-{n}"`, BREAKING in `"INV-" + n`, and RISKY in `n == "1001"` (that comparison silently becomes always-false).
- **Fixes are surgical.** Edits are byte-range splices taken from AST positions. Only the exact tokens change, and comments, formatting, encodings and CRLF line endings are left alone. Every fix is checked: the file must still parse, the finding must be gone on a fresh scan, and your tests must pass. Otherwise every file is restored byte for byte.
- **Conservative by default.** Anything DriftPilot can't trace is RISKY, never SAFE.

## Repository repair agent preview

Run `driftpilot agent run` for an offline inventory of a saved incident. The
[agent guide](docs/agent-guide.md) describes the optional Groq tool loop, Linux
or WSL Bubblewrap runner, independent unittest checks and review-only patch
delivery. This is an experimental path for single-endpoint incidents. It is
separate from the original function-level fixer and the ShipDesk dashboard.
See the [live freight evaluation](docs/evaluations/freight.md) for the patch and review findings.
To watch the agent repair a six-API application in your editor, see the
[Order Hub demo](#order-hub-the-repository-agent-live-in-your-editor).

## Quickstart

### Connect an existing Python project

Install from a local checkout with `python -m pip install .` in this repository,
then change to the consumer repository. The onboarding commands work offline.

```bash
driftpilot discover
driftpilot discover --json
driftpilot init
driftpilot doctor
```

- `discover [directory]` lists call sites in Python source without importing the
  application. It recognizes common requests and HTTPX imports, literal URLs,
  simple base constants and HTTPX clients with literal base URLs. It skips
  virtual environments, test directories and hidden directories. URLs assembled
  at runtime can be unresolved. Wrappers, injected clients and SDK calls may be
  missed. An empty list does not prove a project has no API dependencies.
- `init [directory]` creates a new `driftpilot.yaml`. It combines duplicate routes
  and leaves every probe disabled. An existing file is preserved. Query strings,
  request headers and embedded credentials are excluded. Review hostnames and
  paths for sensitive identifiers before sharing the inventory.
- Edit the draft. Check the origin and method, add required parameters and
  environment references for credentials, and enable `probe: true` on selected
  read-only sandbox endpoints. Set `verify.test_command` to the consumer test
  command before using model repairs. Generated endpoint IDs should stay stable
  once you record a baseline. Resolve duplicate method/path matches by
  separating configurations and narrowing source paths.
- `doctor [-c path]` checks local setup. Exit 1 indicates blockers such as no
  active endpoints, missing source paths or ambiguous routes. Missing baselines
  and test commands are advisory for monitoring. Exit 2 indicates a configuration
  or tool failure. Doctor does not contact services or execute the test command.

After review, run `driftpilot scan` to inspect consumer coverage, then
`driftpilot snapshot` to record the first approved baseline. Use
`driftpilot check` for later comparisons. Keep unresolved findings under review.
A probe can contact a remote service, while discovery cannot.

### Try the bundled examples

Requires Python 3.10+.

```bash
git clone <this-repo> driftpilot && cd driftpilot
python -m venv .venv
# Windows (PowerShell):  .venv\Scripts\Activate.ps1
# Windows (Git Bash):    source .venv/Scripts/activate
# macOS / Linux:         source .venv/bin/activate
python -m pip install -e ".[dev,demo]"        # add ,llm for Claude-assisted fixes
```

Add a `driftpilot.yaml` to the project that calls the API:

```yaml
version: 1
apis:
  payflow:
    base_url: ${PAYFLOW_BASE_URL}
    auth:
      value: ${PAYFLOW_API_KEY}      # read from the environment, never written to disk
      placement: query               # query | header
      name: api_key                  # query param or header name
    endpoints:
      - id: list_invoices
        method: GET
        path: /invoices
        params: {page: 1, limit: 2}
code:
  paths: [src]
verify:
  test_command: "{python} -m pytest -q"   # {python} = the interpreter running DriftPilot
```

Then:

```bash
driftpilot snapshot     # record the baseline (commit .driftpilot/baseline/)
driftpilot check        # later: what changed, and does it break us?
driftpilot fix          # apply verified auto-fixes (use --dry-run to preview)
driftpilot accept       # adopt the new behaviour as the baseline
```

Use a **sandbox or test-mode key** for probing, never a production key with write access.

## Demo

### Order Hub: the repository agent live in your editor

`demo/orderhub/` is a back-office app (`hub/`) that depends on six provider APIs (shipping,
payments, inventory, tax, CRM, notifications), each read through a different client pattern:
a client class, an async client, a re-exported function, typed models and services that combine
them. A local server plays all six providers; any one of them can switch to a v2 response that
changes meaning, not just names (grams vs kilograms, decimal strings vs cents, reserved stock,
basis points vs percent, split names with nulls, renamed delivery states).

Nothing about the repair is scripted. The agent gets the saved contract change and the
repository, then chooses what to search and read, plans, edits, runs the tests in the sandbox and
revises. It is verified by independent checks it never sees (`demo/.hub/checks/`), and only a
verified candidate is written into the checkout, so the file changes in VS Code and the diff
appears in Source Control.

Needs `GROQ_API_KEY` (environment or `.env`) and, on Windows, a WSL Ubuntu with `bwrap` and
`prlimit` (`sudo apt install bubblewrap util-linux`); the agent's tests run there.

```powershell
python -m demo.orderhub serve              # terminal 1: the six providers on 127.0.0.1:8770
python -m demo.orderhub setup              # creates demo/.hub/shop (a git repo) + demo/.hub/checks
code demo/.hub/shop                        # its terminals get driftpilot, demo.orderhub, WSL distro

# in a VS Code terminal of the shop:
python -m hub.main                         # 10/10 sections OK
driftpilot snapshot
python -m demo.orderhub drift shipping     # a provider changes (prints the next commands)
python -m hub.main                         # the dock and loading sections now fail
driftpilot check
driftpilot agent run --share-with-groq --checks ../checks/test_shipping.py --apply
git diff ; git commit -am "migrate shipping" ; driftpilot accept
```

`agent run` streams the agent's notes as it works (`step`, `note`, `plan`, `edit`, `test`,
`check`, `apply`). `python -m demo.orderhub master` runs all six incidents unattended (a fresh
workspace, one drift at a time, accept after each verified repair) and prints a scorecard that
also re-runs the held-out checks itself, so a "verified" that does not hold is reported as a
**false success**. It is the master test for the agent; `tests/test_orderhub.py` proves the
incidents and the controller offline with a scripted model.

### Interactive repair dashboard

From this checkout with the development dependencies installed, run
`python -m demo.dashboard.server` and visit [the dashboard](http://127.0.0.1:8790).
On Windows you can use `.\.venv\Scripts\python.exe -m demo.dashboard.server`.

**Recorded run** opens the saved Groq demonstration without using credits.
Select v1 for the original board, v2 for the schema and unit changes, or v3 for
authentication and pagination. Switch between the source diff and the checks.

**Run live demo** asks for confirmation before sending ShipDesk functions and test
feedback to Groq. Set `GROQ_API_KEY` in the root `.env` first. The key indicator
checks for a value only. Model-generated Python runs with your local permissions.
The runner uses a fresh temporary Git repository, then removes it. The dashboard
keeps the latest result in memory until another run starts or the server stops.
Leave the server running through completion. Press Ctrl+C afterward to stop it.

Refresh the page to reconnect to the latest run. If a run stops, check its status
before retrying. A connection failure means the server could not reach Groq.
A rejected repair may display an **Unverified proposal** for inspection.
Only **Matches v1** confirms the original dispatch output was reproduced.
Switch to **Recorded run** to inspect a completed example without another request.

### Command-line shipping demo

Run this from the project root after installing the development dependencies and setting
`GROQ_API_KEY=your_key_here` in the project root `.env`. The CLI looks in the current directory. An environment variable takes precedence. Git must be on your PATH.

```powershell
.\.venv\Scripts\python.exe demo/agentic/run_agentic_demo.py --keep
```

The runner starts ParcelHub locally and prints the ShipDesk dispatch board on v1.
After the v2 and v3 upgrades, look for failing consumer tests, the proposed code changes,
and the restored board. Each repair must reproduce the v1 board. The runner uses
`fix --llm-only` and stops if the model cannot provide a verified repair. Groq receives
affected functions and may receive test output on retries. The next run replaces
`demo/agentic/.work`, including any retained local review branches.

For an offline integration check, run
`python -m pytest tests/test_agentic.py -k full_demo -q`. This test serves scripted
chat responses locally. It exercises the transport and patch workflow without measuring
a live model's ability to generate code.

### PayFlow walkthrough

**Try it yourself, in a browser:**

```bash
python demo/live_demo.py        # opens http://127.0.0.1:8800/
```

One local page with three parts: buttons to switch the fake API between v1, v2 and v3, the billing app's source (the lines DriftPilot patches light up), and buttons that run the real commands (`Run the app`, `driftpilot check`, `fix --dry-run`, `fix`, `accept`) and show their output. `Start over` resets everything. It works on a scratch copy in `demo/.live/` (deleted when you stop it with Ctrl+C), listens on `127.0.0.1` only, and never touches your checkout. Options: `--port N` (a free port is used if it is busy), `--no-browser`, `--workdir PATH`.

**Or watch a scripted run, or a recorded one:** `python demo/run_demo.py` walks through the same story in the terminal (below), and `python demo/make_showcase.py` writes `demo/showcase.html`, a single page built from a real run that you can open or share.

The repository ships a fake payments API, "PayFlow", that can switch between three versions, plus a small billing app that uses it.

```bash
python demo/run_demo.py
```

The script copies the billing app to `demo/.work/` (so your checkout stays clean and the demo can be re-run), starts the fake API on a free local port, runs the stages below, prints every command with its output and exit code, and stops the server again. It checks what each stage should do and exits 0 only if all of it happened; the last lines are a checklist. It needs the `demo` extra (`pip install -e ".[demo]"`, included in `.[dev,demo]`) and no network access beyond `127.0.0.1`.

| Flag | Effect |
|---|---|
| `--non-interactive` | Never pause. (Without it the script waits for Enter between stages, but only when stdin is a terminal.) |
| `--keep` | Leave `demo/.work/` in place afterwards, so you can look at the baseline, reports and the patched `billing.py`. Otherwise it is deleted. |
| `--port N` | Use this port instead of a free one. |
| `--llm` | Also run `driftpilot fix --llm` after the v3 rollback. Without Anthropic credentials (or the `llm` extra) that step is reported as skipped; with them it has to succeed (exit 0, consumer tests passing) or the demo fails. |

The stages:

| Stage | Provider behaviour | What DriftPilot does |
|---|---|---|
| v1 | `amount`, `number: "1001"`, `memo`, `?api_key=`, `?page=` + `has_more` | `snapshot` records the baseline. The app's tests pass. |
| v2 | `amount` → `amount_due`, `number` becomes an int, `memo` removed, `currency` added | The app's tests fail. `check` reports 2 BREAKING and 2 SAFE. `fix` renames the key and wraps `str(...)`, the tests pass, and `accept` adopts v2. |
| v3 | Auth moves to `Authorization: Bearer`, pagination moves to `cursor` / `next_cursor` | `check` reports 2 BREAKING. `fix` can move the auth automatically, but the pagination change still fails the tests, so the patch is **rolled back** and the report includes a suggested pagination patch. With `--llm` and Anthropic credentials, Claude drafts the rewrite and it is kept only if the tests pass. |

To run the fake API by hand, for example to try `driftpilot snapshot` against it:

```bash
python -m uvicorn demo.provider.app:app --port 8765          # the key is $PAYFLOW_API_KEY, default demo-key
driftpilot snapshot -c demo/driftpilot.yaml                  # writes demo/.driftpilot/
curl -X POST localhost:8765/__admin/version -H "Content-Type: application/json" -d '{"version": "v3"}'
```

### The agent-driven demo: a model fixes the code

The PayFlow demo above is mostly mechanical: a rename and a cast. This second demo is one where
no rule-based patch can work, so a model has to read the code, understand the change and rewrite it.
It lives in `demo/agentic/` and has its own fake API and its own app:

- **ParcelHub** (`demo/agentic/parcelhub/app.py`), a fake shipping API. v1 -> v2 renames `status` to
  `state`, replaces `weight_kg` with `weight: {"value": 1200, "unit": "g"}` (**grams**, so a naive
  rename gives totals that are 1000 times too big) and flattens `destination` into
  `destination_city` / `destination_country`. v2 -> v3 moves auth from `X-API-Key` to
  `Authorization: Bearer` and paging from `page` to `cursor`.
- **ShipDesk** (`demo/agentic/shipdesk/`), a small dispatch-board app that calls it, with its own tests.

```bash
# PowerShell:  $env:GROQ_API_KEY = "gsk_..."          bash:  export GROQ_API_KEY=gsk_...
python demo/agentic/run_agentic_demo.py
```

It copies ShipDesk into a scratch git repository (`demo/agentic/.work/`, removed afterwards unless
`--keep`), starts ParcelHub, and for v2 and then v3: shows the app's tests failing, runs `check`,
runs **`fix --llm-only`** (the model rewrites the code; a failing test sends its output back for a
retry), shows the tests passing, runs `pr` (a branch, a commit and a pull request description), and
`accept`. Unlike every test, **it calls a real model**, so it needs a Groq key (console.groq.com) and
network access to `api.groq.com`; results can vary from run to run, and a fix that never passes is
rolled back (the demo then says so and stops). Flags: `--port N`, `--keep`, `--model ID`,
`--attempts N`.

## Configuration reference

```yaml
version: 1
state_dir: .driftpilot            # contracts, reports, events (relative to this file)

apis:
  <api-name>:
    base_url: https://api.example.com        # ${ENV} and ${ENV:-default} work in any string (default if unset or empty)
    timeout_s: 10
    auth:
      value: ${EXAMPLE_KEY}                  # omit for unauthenticated APIs
      placement: header                      # query | header
      name: Authorization
      scheme: Bearer                         # header value becomes "Bearer <value>"
      alternatives:                          # tried, in order, only if the configured placement gets 401/403
        - {placement: header, name: Authorization, scheme: Bearer}
        - {placement: header, name: X-API-Key}
        - {placement: query,  name: api_key}
        - {placement: query,  name: access_token}
    endpoints:
      - id: list_invoices                    # unique within the API
        method: GET                          # only GET/HEAD are probed unless probe.allow_unsafe_methods
        path: /invoices/{id}
        path_params: {id: in_1}              # values used when probing
        params: {limit: 2}
        headers: {}
        pagination: auto                     # auto | none
        probe: true                          # false = never probed (usage still scanned)
      - id: invoice_paid                     # webhooks: shape from samples, checked at runtime
        kind: webhook
        samples: [fixtures/invoice_paid.json]
        handler: src/webhooks.py:on_invoice_paid   # its first parameter is the payload

probe:
  max_pages: 3
  max_array_items: 50
  delay_s: 0.2
  allow_unsafe_methods: false
  store_examples: true          # hashed example values used for rename detection

code:
  paths: [src]
  exclude: ["src/**/test_*.py"]

verify:
  test_command: "{python} -m pytest -q"
  timeout_s: 600

llm:
  provider: anthropic           # anthropic | groq
  model: claude-opus-5-5        # for groq the default is openai/gpt-oss-120b
  max_tokens: 16000
  attempts: 1                   # 1-5: with fix --llm, tries again after a rollback (see below)
```

With `provider: groq` the key comes from the environment variable `GROQ_API_KEY` (never from this
file); `GROQ_BASE_URL` moves the endpoint. `attempts` above 1 lets `fix --llm` retry after a rollback:
each retry starts from the original files and tells the model why the last try failed (the tests'
output, or which finding the re-scan still saw and where) and shows it the code it wrote.

`code.paths` entries are files or directories, relative to the config file; every `*.py` below them is scanned. Directories named `__pycache__`, `.git`, `.venv`, `venv`, `node_modules` or `.tox`, and any directory holding a `pyvenv.cfg` (a virtualenv), are skipped. `code.exclude` globs are matched against each file's path relative to the config file, written with `/`; `*` also matches `/`, so `src/**/test_*.py` and `src/*/test_*.py` behave alike. Source files must be UTF-8 (a different `# coding:` is skipped with a warning), because fixes edit exact bytes.

## CLI reference

| Command | Purpose | Exit codes |
|---|---|---|
| `driftpilot snapshot [--api A] [--endpoint E] [--force]` | Probe and write baseline contracts (webhooks: from their sample files). Refuses to overwrite without `--force`. An endpoint whose probe fails is reported and gets no baseline. If the configured auth is rejected but an alternative works, it says so. Also writes `.driftpilot/.gitignore`. | 0 ok · 1 some endpoints failed · 2 tool/config error |
| `driftpilot scan [--json]` | Usage scan only. No network access. Prints a per-endpoint table (call sites, reads, unresolved reads, auth sites, paging loops) and writes `.driftpilot/usage.json`: where each endpoint is called and which fields are read, with file, line, path, access, context, reason and (for an unresolved read) the path of the value it lost, but no byte offsets. With `--json` the document is also printed to stdout and the table moves to stderr. | 0 · 2 |
| `driftpilot check [--fail-on breaking\|risky\|never] [--offline] [--events PATH]` | Probe (saving `.driftpilot/observed/`), diff against the baselines, scan your code, classify, and write `.driftpilot/reports/drift-report.md` and `.json`. Warns about endpoints with no baseline. `--offline` reuses the last observed contracts instead of probing. `--events PATH` also merges the drift the runtime watcher saw in real traffic (see below); a missing file is a warning, not an error. An endpoint that can't be probed is a RISKY `endpoint_unreachable` finding. | 0 nothing at/above threshold · 1 findings at/above threshold · 2 tool/config error |
| `driftpilot fix [--dry-run] [--llm] [--llm-only] [--no-verify]` | Needs a prior `check`. Applies the `auto` fixes (rename a key, cast a changed type, move auth), re-scans to confirm each finding is now SAFE, runs `verify.test_command`, and **rolls back every file** if any step fails. Findings with no automatic fix stay, with a suggestion. `--dry-run` only writes the patch (and never calls Claude). Writes `.driftpilot/reports/fix.patch` (kept for review even after a rollback; a credential written in your code is shown as `***`). **`--llm`** then asks Claude to rewrite, one function at a time, the code that holds a finding no mechanical fixer could handle (a paging loop, an uncertain rename, a removed field). It needs `pip install 'driftpilot[llm]'` and credentials (`ant auth login`, or `ANTHROPIC_API_KEY`); without them those findings just stay, with the note `LLM unavailable: ...`. Claude's rewrite goes through the same gates as every other fix: a fresh scan must show the finding resolved and your tests must pass, or all files, the mechanical fixes included, are rolled back. **`--llm-only`** skips the rule-based fixers altogether: the model fixes every finding, the auto-fixable ones too (it implies `--llm`). With `llm.provider: groq` the model is the Groq one. With `llm.attempts` above 1 a rolled-back model fix is retried with the failure fed back. After a fix that kept something, `.driftpilot/reports/last-fix.json` records what was kept (for `pr`). | 0 everything fixed and verified, or nothing to fix · 1 findings remain or rolled back · 2 tool/config error (including a missing `check`) |
| `driftpilot pr [--branch NAME] [--base BRANCH] [--push] [--dry-run]` | After `fix`: creates the branch `driftpilot/<api>-<fingerprint>`, commits **only the Python files the fix changed under `code.paths`** (anything else you have modified stays as it is, and if other changes are staged it stops), and writes the pull request description to `.driftpilot/reports/pr-body.md`: what drifted, how it was checked, how to undo it, and the patch (credentials shown as `***`). Your current branch gets no new commit (you end up on the new branch). `--push` also pushes the branch and opens a **draft** pull request with `gh`; it never force-pushes, approves or merges. `--dry-run` writes the description and changes nothing in git. Needs `git` (and `gh` for `--push`). | 0 · 2 (not a git repository, nothing to commit, branch taken, ...) |
| `driftpilot agent run [--share-with-groq] [--checks FILE] [--apply] [--max-actions N] [--quiet]` | The repository agent on the saved incident (see the [agent guide](docs/agent-guide.md)). Streams live notes unless `--quiet`. `--apply` writes a **verified** candidate into the checkout after re-checking every file's hash (all files or none); otherwise it only writes `candidate.patch` under `.driftpilot/reports/agent/<job>/`. On Windows the sandbox runs in the WSL distro named by `DRIFTPILOT_WSL_DISTRO` (default `Ubuntu`). `agent status` and `agent report` show the latest job. | 0 verified or unaffected · 1 any other outcome · 2 tool/config error |
| `driftpilot accept [--api A] [--endpoint E]` | Observed contract → baseline. The old baseline goes to `history/<UTC time>/`. Refuses (exit 2) to accept a contract whose probe failed, since that would hide real drift. Says so when there is nothing to accept. | 0 · 2 |

All commands take `--config PATH` / `-c PATH` (default `./driftpilot.yaml`), either before or after the command: `driftpilot -c x.yaml check` and `driftpilot check -c x.yaml` are the same. If both are given, the one after the command wins.

## Runtime watcher

```python
import httpx
from driftpilot.watch import instrument, observe

client = instrument(httpx.Client(base_url="https://api.payflow.example"), config="driftpilot.yaml")
# ... use client as usual; drift is appended to .driftpilot/events.jsonl

# Webhooks: check an inbound payload against the webhook's baseline
observe(payload, config="driftpilot.yaml", api="payflow", endpoint="invoice_paid")
```

The watcher **fails open**: any internal error is swallowed and your request proceeds untouched (a baseline that cannot be loaded just turns it off, with a warning). It logs each distinct drift once, and an event holds only paths, types and change kinds. Bodies, query strings, headers and concrete URLs are never logged. For `httpx.AsyncClient` use `instrument_async`.

What it reports from a single response: a field that was always present and is now missing, a rename, a type change, a field that became nullable, and a changed status. It does not report new fields or fields that were only sometimes present, because one response can't tell. An error response (non-2xx) is only checked for its status, and outages and rate limits (5xx, 408, 425, 429) are ignored altogether: they are not a change of behavior, and a logged event would be reported again by every `check --events`. A 401, 403, 404 or 410 is reported. Options: `api="payflow"` (otherwise the API is found from the request's host), `sample_rate=0.1` to look at a share of the responses, and `events_path=` (default `<state_dir>/events.jsonl`).

`driftpilot check --events .driftpilot/events.jsonl` classifies those changes against your code like any other (they are marked **runtime** in the reports). `fix` works from what a probe sees, so a runtime-only finding is something to look at now, and gets fixed once the change reaches the endpoint you probe. A change the probe reported too is shown once, as the probe's. After `driftpilot accept`, older events that describe drift the new baseline already contains are ignored.

**Webhooks.** A `kind: webhook` endpoint has no URL to probe: its baseline comes from the sample files, and `observe()` checks each inbound payload (the parsed JSON, or the raw `bytes`/`str` body a web framework gives you) against it. If the endpoint names a `handler` (`src/webhooks.py:on_invoice_paid`), `scan` treats that function's first parameter as the payload, so `payload["data"]["amount"]` counts as a read of the webhook and `check` can rate drift in it BREAKING, RISKY or SAFE (and `fix` can edit the handler). The handler file must be under `code.paths`.

## CI

[examples/github-workflow.yml](examples/github-workflow.yml) is a GitHub Actions workflow for the repository that *calls* the API. It runs daily (and on demand) and:

1. runs `driftpilot check --fail-on breaking`;
2. on exit 1 (BREAKING findings) runs `driftpilot fix`, and if that kept a verified patch, runs `driftpilot accept`, pushes a branch and opens a pull request with `gh pr create --body-file .driftpilot/reports/drift-report.md`;
3. if `fix` could not repair everything (a pagination change, say) or `check` itself failed (exit 2), uploads `.driftpilot/reports/` as a build artifact and fails the job, so that a person looks at it.

The sandbox key comes from a repository secret and reaches DriftPilot only as the environment variable your `driftpilot.yaml` names. Adapt the install step, the base URL and the secret's name. It's an example: this repository doesn't run it.

## Safety and privacy

- **Probes are read-only by default.** Only `GET` and `HEAD` are sent, with timeouts, a page cap, a delay between requests and an auth-retry cap. Use sandbox credentials.
- **The key stays with the configured host.** Redirects are not followed, and a next-page `Link` that points to another host is not followed.
- **Secrets stay in the environment.** Auth values are never written to contracts, reports, events, logs or prompts.
- **Example values are stored as truncated SHA-256 hashes.** Low-entropy values (small numbers, enums) can be guessed from their hashes. For sensitive APIs, set `probe.store_examples: false` (rename detection then relies on names and types).
- **Fixes are all-or-nothing.** DriftPilot only edits files under `code.paths`, and rolls everything back if parsing, re-scanning or your tests fail.
- **Model verification** ? The CLI requires a nonblank `verify.test_command` for model edits and rejects `--no-verify` with either model flag. Dry runs remain available.
- **The model is opt-in** (`fix --llm` or `--llm-only`; no client is created without it, and a dry run never calls it). It receives only the affected function and a description of the change (paths and types, never values), plus, on a retry, the tests' output and its own previous code, with secrets redacted, in one request per function. Its answer is used only if it keeps the function's name and parameters, defines nothing else, adds no imports and parses. Credentials: for Claude run `ant auth login` or set `ANTHROPIC_API_KEY`; for Groq set `GROQ_API_KEY`. **Your function source and test output do leave your machine** (to Anthropic or Groq, whichever `llm.provider` names): don't use `--llm` on code you may not share.

## Limitations

- **Python consumers only.** Usage tracing follows values within a module (assignments, loops, comprehensions, `extend`/`+=`/`append`, and the returns and parameters of the module's top-level functions). It doesn't follow values across modules or through classes, methods, dataclasses or pydantic models: a response handed to one, or returned from a method, is reported as an unresolved read, which is RISKY. Values that go through `list`, `sorted`, `enumerate`, `zip`, `max`, `dict(...)`, comprehensions, lambdas in `key=`/`map`/`filter` and similar are followed. Values handed to other libraries' code (for example `pandas.DataFrame(rows)`) are not.
- **Inferred contracts only cover what the probes saw.** Fields absent from every sample, rare enum values and error-response shapes aren't covered.
- **Rename detection is a heuristic** with a confidence score. Low-confidence renames are never auto-fixed.
- **Probing needs a sandbox account.** Non-GET endpoints aren't probed by default. Webhooks need sample payloads and/or the runtime watcher.
- **Pagination fixes are suggestions**, unless `--llm` is used and your tests pass.
- **JSON over HTTP only**: no GraphQL, gRPC or XML.
- DriftPilot complements provider changelogs and contract tests. It doesn't replace them.

## Roadmap (not in v1)

- Preview probing: send the provider's "next version" header to catch breakage before it ships.
- Watchers for `requests` and `aiohttp`. A TypeScript usage scanner. Importing OpenAPI specs as the baseline.

## Project layout

```text
pyproject.toml                 # deps: httpx, typer, rich, pyyaml, pydantic; extras: demo, dev, llm
src/driftpilot/
  config.py      # driftpilot.yaml models, ${ENV} interpolation, secrets
  shape.py       # JSON → shape (path → type counts, presence, hashed examples); merge
  contract.py    # per-endpoint contract; .driftpilot/{baseline,observed,history}/ store
  probe.py       # canary prober: auth fallback detection, pagination detection
  diff.py        # contract diff → changes; collapsing; rename heuristic; pagination folding
  usage.py       # AST scanner: call sites, field reads + context, auth & pagination sites
  classify.py    # change × usage → BREAKING / RISKY / SAFE + fix plan
  fixers/        # edit.py (byte splices), rename_key, type_coerce, auth_move, pagination (suggest), llm, groq
  pr.py          # branch + commit + pull request description for a fix
  report.py      # terminal (rich), drift-report.md, drift-report.json
  watch.py       # runtime httpx hook + observe() for webhooks
  cli.py         # snapshot | scan | check | fix | accept | pr
demo/
  provider/app.py              # PayFlow fake API (v1/v2/v3) + POST /__admin/version
  consumer/                    # billing app + its own tests
  driftpilot.yaml
  run_demo.py                  # cross-platform walkthrough (works on Windows, macOS, Linux)
  live_demo.py                 # interactive demo: a local web page you click through
  make_showcase.py             # writes showcase.html from a real run
  agentic/                     # the agent-driven demo: parcelhub/ (fake API), shipdesk/ (app),
                               #   driftpilot.yaml, run_agentic_demo.py (needs GROQ_API_KEY)
  orderhub/                    # repository-agent demo + master test: six fake APIs (provider.py),
                               #   the app template (shop/), incidents.py, python -m demo.orderhub
examples/github-workflow.yml
tests/
```

## Development

Start with the [current plan](plan.md). The [original plan](docs/history/plan.md) and [build specification](CLAUDE.md) document the inherited design.

```bash
python -m pytest -q                # full suite, including the e2e tests (about 25 s more)
python -m pytest -q -m "not e2e"   # without them
python -m pytest -q -m e2e         # only the end-to-end demo: a real local uvicorn server,
                                   # the CLI as subprocesses, and run_demo.py
ruff check .
```
