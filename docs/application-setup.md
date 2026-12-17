# Use DriftPilot with a Python application

Follow this guide from PowerShell. For practice, use a disposable application and a local or sandbox API. No access to an existing private project is needed to run the [bundled demonstrations](../README.md#demo).

## 1. Install once

Use Python 3.10 or later. If you already installed the user-level tool, check it first.

```powershell
Get-Command driftpilot
driftpilot --help
driftpilot agent --help
```

If PowerShell cannot find the command, run the following from the **DriftPilot checkout** containing pyproject.toml. This option uses uv and keeps the tool connected to the checkout.

```powershell
uv tool install --editable .
uv tool update-shell
```

Open a new terminal if PATH changed. Alternatively, activate a dedicated Python environment and run `python -m pip install -e .` there. The executable is available while that environment is active. Use `python -m driftpilot --help` with the same interpreter to diagnose a missing launcher.

## 2. Discover integrations offline

Switch to the **consumer repository**. Replace the example path with the project root.

```powershell
Set-Location "D:\Projects\SampleConsumer"
driftpilot discover
driftpilot discover --json
driftpilot init
driftpilot doctor
```

Discovery reads Python source without executing the app. It recognizes common Requests and HTTPX calls. SDKs, custom wrappers and runtime-generated URLs can be missed. Review warnings and add any missing integrations manually. Review paths for sensitive identifiers before sharing output.

Init writes driftpilot.yaml with probes disabled. It preserves existing files and writes nothing if it finds no supported calls. In that case start with the example below. Doctor can initially exit 1 because no endpoint is enabled. Pass `-c path/to/driftpilot.yaml` to a command when running outside the consumer root.

## 3. Review the configuration

This example assumes a local test provider that serves JSON at GET /products. Start that provider separately. Replace its address, paths and endpoint names as appropriate.

```yaml
version: 1
apis:
  catalog:
    base_url: http://127.0.0.1:8000
    endpoints:
      - id: list_products
        method: GET
        path: /products
        probe: true
code:
  paths: [src]
  exclude: ["tests/*", "*/tests/*"]
verify:
  test_command: "{python} -m unittest discover -s tests"
llm:
  provider: groq
```

Use an existing source directory, for example `paths: ["."]` for modules at the project root. Keep endpoint IDs stable. Check required headers, authentication and sample parameters against the [configuration reference](../README.md#configuration-reference). Enable only reviewed, safe endpoints. Use sandbox credentials. Private endpoints must be reachable from the machine running DriftPilot.

The verify command applies to the original fixer. Its `{python}` placeholder uses DriftPilot's interpreter, which may differ from your application environment. The repository agent has a separate isolated test runner.

## 4. Record and check

```powershell
driftpilot doctor
driftpilot scan
driftpilot snapshot
driftpilot check
```

Doctor and scan work offline. Snapshot and check contact enabled providers. Snapshot records the known-good API version. Run check again after a provider change, keeping the original baseline. For offline reanalysis use `driftpilot check --offline` after an observation exists.

Check normally exits 0 when no breaking change is detected, 1 for a breaking finding and 2 for a tool or configuration error. Inspect warnings even on exit 0. See `.driftpilot/reports/drift-report.md` and the JSON report alongside it. There is no continuously running monitor by default.

## 5. Investigate and optionally repair

```powershell
driftpilot agent run
driftpilot agent status
driftpilot agent report
```

Without sharing, run produces a local inventory. A needs_review result can be expected. A missing contract means you need an approved baseline and a later check for the same endpoint. A clean comparison gives the agent nothing to repair.

For a model run, read the [agent requirements and disclosure rules](agent-guide.md). Use only a project approved for Groq. Put `GROQ_API_KEY=your_key_here` in the consumer root .env and add .env to **that repository's** .gitignore. An existing process variable takes precedence. The built-in .env reader handles the Groq key only.

The preview needs Linux or Ubuntu on WSL with Bubblewrap and prlimit, one changed endpoint, a failing standard-library unittest under tests/, and an external independent unittest file for verification. The isolation environment does not inherit the application's virtual environment.

```powershell
driftpilot agent run --share-with-groq --checks "..\validation\test_business.py"
driftpilot agent report
```

Sharing allows selected Python excerpts, contract evidence and test output to leave the machine and consumes model quota. Review the candidate in `.driftpilot/reports/agent/<job>/`. The agent leaves source files untouched. A verified report covers only the supplied checks. Review and integrate the patch separately, run your full application tests and repeat `driftpilot check`. Run `driftpilot accept` only after reviewing all observed changes and confirming the application handles them.
