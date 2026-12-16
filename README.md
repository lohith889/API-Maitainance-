# DriftPilot

**Find third-party API changes that will break your code, before production does, and patch the simple ones automatically.**

> **Status: in development.** `snapshot`, `scan`, `check` and `accept` work; `fix` (including `--llm`), the runtime watcher and webhook handler tracing are still being built. This README describes the planned v1. It is being built in phases (see [CLAUDE.md](CLAUDE.md)), and each phase's progress is tracked there. If a command below doesn't work yet, its phase hasn't shipped.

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
┏━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Severity ┃ Change                          ┃ Fix                            ┃ Used at                ┃
┡━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━┩
│ BREAKING │ field_renamed                   │ auto / rename_key              │ consumer/billing.py:31 │
│          │ $.data[].amount →               │ Rename the key amount ->       │                        │
│          │ $.data[].amount_due             │ amount_due at 1 place.         │                        │
│          │ int → int                       │                                │                        │
│ BREAKING │ type_changed                    │ auto / type_coerce             │ consumer/billing.py:36 │
│          │ $.data[].number                 │ Field number changed type (str │                        │
│          │ str → int                       │ -> int): wrap the reads that   │                        │
│          │                                 │ need it in a conversion.       │                        │
│ SAFE     │ field_added                     │ none                           │                        │
│          │ $.data[].currency               │ New field; nothing in your     │                        │
│          │ str                             │ code depends on it.            │                        │
│ SAFE     │ field_removed                   │ none                           │                        │
│          │ $.data[].memo                   │ No code reads this field.      │                        │
│          │ str                             │                                │                        │
└──────────┴─────────────────────────────────┴────────────────────────────────┴────────────────────────┘
Summary: 2 breaking, 0 risky, 2 safe
Report: .driftpilot/reports\drift-report.md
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

## Quickstart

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

The repository ships a fake payments API, "PayFlow", that can switch between three versions, plus a small billing app that uses it.

```bash
python demo/run_demo.py
```

The script copies the billing app to `demo/.work/`, so your checkout stays clean and the demo can be re-run. It then walks through:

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
  model: claude-opus-5-5
  max_tokens: 16000
```

`code.paths` entries are files or directories, relative to the config file; every `*.py` below them is scanned. Directories named `__pycache__`, `.git`, `.venv`, `venv`, `node_modules` or `.tox`, and any directory holding a `pyvenv.cfg` (a virtualenv), are skipped. `code.exclude` globs are matched against each file's path relative to the config file, written with `/`; `*` also matches `/`, so `src/**/test_*.py` and `src/*/test_*.py` behave alike. Source files must be UTF-8 (a different `# coding:` is skipped with a warning), because fixes edit exact bytes.

## CLI reference

| Command | Purpose | Exit codes |
|---|---|---|
| `driftpilot snapshot [--api A] [--endpoint E] [--force]` | Probe and write baseline contracts (webhooks: from their sample files). Refuses to overwrite without `--force`. An endpoint whose probe fails is reported and gets no baseline. If the configured auth is rejected but an alternative works, it says so. Also writes `.driftpilot/.gitignore`. | 0 ok · 1 some endpoints failed · 2 tool/config error |
| `driftpilot scan [--json]` | Usage scan only. No network access. Prints a per-endpoint table (call sites, reads, unresolved reads, auth sites, paging loops) and writes `.driftpilot/usage.json`: where each endpoint is called and which fields are read, with file, line, path, access, context, reason and (for an unresolved read) the path of the value it lost, but no byte offsets. With `--json` the document is also printed to stdout and the table moves to stderr. | 0 · 2 |
| `driftpilot check [--fail-on breaking\|risky\|never] [--offline] [--events PATH]` | Probe (saving `.driftpilot/observed/`), diff against the baselines, scan your code, classify, and write `.driftpilot/reports/drift-report.md` and `.json`. Warns about endpoints with no baseline. `--offline` reuses the last observed contracts instead of probing. `--events` (runtime drift events) is not available yet. An endpoint that can't be probed is a RISKY `endpoint_unreachable` finding. | 0 nothing at/above threshold · 1 findings at/above threshold · 2 tool/config error |
| `driftpilot fix [--dry-run] [--llm] [--no-verify]` | Apply fixes for the current findings, verify, and roll back on failure. Writes `.driftpilot/reports/fix.patch`. | 0 everything fixed and verified · 1 findings remain or rolled back · 2 tool/config error |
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

The watcher **fails open**: any internal error is swallowed and your request proceeds untouched. It logs each distinct drift once, and an event holds only paths, types and change kinds. Bodies, query strings and headers are never logged. `driftpilot check --events .driftpilot/events.jsonl` merges runtime findings into the report.

## CI

[examples/github-workflow.yml](examples/github-workflow.yml) is a scheduled workflow that runs `driftpilot check` daily. On BREAKING findings it runs `driftpilot fix` and opens a pull request with the drift report as the PR body. It's an example to adapt and isn't run by this repository.

## Safety and privacy

- **Probes are read-only by default.** Only `GET` and `HEAD` are sent, with timeouts, a page cap, a delay between requests and an auth-retry cap. Use sandbox credentials.
- **The key stays with the configured host.** Redirects are not followed, and a next-page `Link` that points to another host is not followed.
- **Secrets stay in the environment.** Auth values are never written to contracts, reports, events, logs or prompts.
- **Example values are stored as truncated SHA-256 hashes.** Low-entropy values (small numbers, enums) can be guessed from their hashes. For sensitive APIs, set `probe.store_examples: false` (rename detection then relies on names and types).
- **Fixes are all-or-nothing.** DriftPilot only edits files under `code.paths`, and rolls everything back if parsing, re-scanning or your tests fail.
- **Claude is opt-in** (`fix --llm`). It receives only the affected function and a description of the change, with secrets redacted. Credentials: run `ant auth login`, or set `ANTHROPIC_API_KEY`.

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
  fixers/        # edit.py (byte splices), rename_key, type_coerce, auth_move, pagination (suggest), llm
  report.py      # terminal (rich), drift-report.md, drift-report.json
  watch.py       # runtime httpx hook + observe() for webhooks
  cli.py         # snapshot | scan | check | fix | accept
demo/
  provider/app.py              # PayFlow fake API (v1/v2/v3) + POST /__admin/version
  consumer/                    # billing app + its own tests
  driftpilot.yaml
  run_demo.py                  # cross-platform walkthrough (works on Windows, macOS, Linux)
examples/github-workflow.yml
tests/
```

## Development

[plan.md](plan.md) gives an overview of the build plan. The interfaces between modules and the tests that gate each phase are in [CLAUDE.md](CLAUDE.md).

```bash
python -m pytest -q          # full suite (includes the e2e demo test)
python -m pytest -q -m "not e2e"
ruff check .
```
