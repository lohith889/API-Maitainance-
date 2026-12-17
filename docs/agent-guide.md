# Repository agent preview

DriftPilot can investigate one saved API incident, search a Python checkout and propose a coordinated patch. The existing `fix` command is separate. This preview never commits, accepts a baseline or opens a PR. It edits the original source only with `--apply`, and only after verification.

## Requirements

- Use a trusted checkout. Run the CLI from an installed DriftPilot environment. Place the configuration at the checkout root. Use a state directory within that root.
- Run `driftpilot snapshot` against the original API, then `driftpilot check` against the changed version. For this preview, only one endpoint should differ. The agent reads saved evidence. It does not re-probe.
- Prepare a reproducing standard-library unittest under `tests/test*.py`. It should replay controlled provider data locally. Include an assertion about an actual consumer output.
- Use Linux with Bubblewrap, prlimit and system Python 3.10 or newer, or Windows with these tools inside a WSL distribution. The distribution is `Ubuntu` unless `DRIFTPILOT_WSL_DISTRO` names another, for example `Ubuntu-26.04`. The verifier runs system Python with no project virtual environment. The initial recipe supports a root package layout, standard-library imports and local Python modules. Pytest, arbitrary shell commands, external services and automatic dependency installation are not supported in this recipe.
- Choose `llm.provider: groq` in driftpilot.yaml for the model run. Put the key in the project root .env or process environment. Do not commit it. A key alone does not enable sharing.

## Read-only investigation

```sh
driftpilot agent run
driftpilot agent report
```

This lists saved changes and direct matches without calling a model. Missing evidence blocks the job. Dynamic dispatch can produce no match. Empty matches do not prove safety.

## Unattended candidate generation

Use only on code you are authorized to disclose to Groq. A single invocation grants the model access to select Python source excerpts throughout the project, paths, interface changes and test feedback. The configured code paths restrict edits, **not reads**. The runner excludes hidden files, common build folders, virtual environments and Git-ignored untracked sources. Redaction of known credentials is best effort. Remove private material and use synthetic data before opting in.

Provide a separate Python unittest file outside the checkout with independent expected results. It runs in the isolated verifier and is excluded from model context. Include the original and changed provider versions and edge cases such as empty lists or mixed units. Its tests should fail on the original consumer and pass on a correct candidate. Do not put credentials in the independent file.

```sh
driftpilot agent run --share-with-groq --checks ../validation/test_business.py --max-actions 24
driftpilot agent status
driftpilot agent report
```

`agent run` prints the job as it happens: the drift, the direct call sites, the original test result, each tool the model picks with its one-line note, its plan, every edit and test, the verification evidence and the outcome. Pass `--quiet` to print only the outcome.

Add `--apply` to write a **verified** candidate into the checkout. Every source file is hash-checked against the snapshot first, and the files are written all or none. A candidate that is not verified, or a checkout that changed during the job, is never applied; the report says why. Review the change with your version control and undo it there. The [Order Hub demo](../README.md#order-hub-the-repository-agent-live-in-your-editor) shows this in an editor.

The agent chooses its tools. It can inspect files, follow imports, search references, plan, edit multiple files, create Python modules, test and discard changes. An edit applies only to the candidate. The controller restricts test changes, new dependencies and paths. The agent can request up to five exploratory test runs. Default limits are 24 model turns and eight minutes checked between calls. Individual requests, provider retries and final checks may extend the wall time. The limits do not guarantee a monetary spend cap.

## Verification and review

The verifier runs the original and candidate suites, checks the test counts, executes independent checks against both snapshots, rescans the candidate for breaking findings, and checks for concurrent source and contract changes. The candidate is mounted read-only in a process with network isolation, a cleared environment, restricted memory, CPU, output and time limits. Never treat test success as proof that adversarial code is harmless. The tests and application share a Python interpreter inside the runner. Review the diff independently.

Each job writes `report.md`, `report.json` and, if edited, `candidate.patch` under `.driftpilot/reports/agent/<job>/`. Review the patch against the exact source revision. Reports can include source excerpts and should remain private. A verified result is evidence for the supplied checks only. A proposal without independent checks remains unverified. The check command and the repair agent do not schedule each other automatically.

| Result | Meaning |
| --- | --- |
| verified | Candidate met the current verification criteria |
| unaffected | No difference in supplied contracts |
| needs_review | Inspection only, insufficient evidence, exhausted budget, or unverified candidate |
| blocked | Input or execution prerequisites unavailable |
| failed | Model request failed |
| cancelled | Operator interrupted the job |

Run exits 0 for verified or unaffected, 1 for other completed reports, and 2 for CLI configuration errors. Status and report read the latest local job. On abrupt process termination, a running record may remain. Start a new run after checking that no worker is active.
