# DriftPilot product plan

A Python team should discover API dependencies in an existing checkout, decide which endpoints to monitor, and receive a tested migration as a draft pull request. The CLI and CI workflow are the primary interfaces. The dashboard demonstrates the workflow. Runtime instrumentation and MCP are optional.

[Previous demo and compatibility results](docs/history/demo-milestone.md) | [Architecture](docs/architecture.md) | [User guide](README.md)

## Implementation record ? 17 December 2026

Phases 1 and 2 are implemented for direct requests and HTTPX integrations. Phase 3 has a working experimental CLI. Independent validation remains open. The [autonomous Python repair agent](docs/autonomous-agent.md) takes priority over broader monitoring.

| Gate | Evidence on Windows with Python 3.11 |
| --- | --- |
| Reusable engine | 297 passed across CLI, classification, comparison, fixers, LLM and watcher tests. |
| Discovery and source analysis | 253 passed across the initial onboarding cases and usage tests. |
| Integration | `python -m pytest -q --tb=short` passed 831 tests with one Starlette deprecation warning. |
| Expanded onboarding | `python -m pytest tests/test_onboarding.py -q` passed all 8 cases, including three added after the full run started. Counts overlap. |
| Wheel | Built and installed the wheel into a separate environment. The temporary catalog consumer made zero requests during onboarding. After explicit opt-in the original contract passed, then a price rename yielded one breaking change. |
| Static checks | `ruff check .` passed. |

Discovery found no supported calls in installed HTTPX, Anthropic, FastAPI or Starlette library sources. Those packages are not representative consumer applications. The Anthropic SDK, for example, delegates through methods such as `self._post`. Zero calls is inconclusive. Phase 3 must investigate indirect consumers. Phase 4 will add runtime evidence to improve discovery.

## Delivery and testing

The first implementation milestone covers phases 1 and 2. Each phase starts with regression cases and ends with its gate below. Record commands, results and gaps before starting the next phase. Run Ruff and the offline suite on integration, then the local end-to-end suite and installed wheel on release. Keep live providers separate from ordinary tests. Retain CLI flags, baseline formats and existing model-only verification.

### 1. Reusable analysis engine

Move shared consumer scanning and classification out of CLI commands. Make results callable by automation, including findings, usage evidence and warnings. Keep network requests, terminal rendering and file mutation separate. Scan again before every repair.

Gate: compare API and CLI results, exercise missing observations, unresolved reads, offline checks, model-only repairs and rollback. Confirm no demo imports in the installed package.

### 2. Repository onboarding

Add offline discover, init and doctor commands for Python repositories. Report literal HTTP calls, dynamic targets and unsupported files with locations. Generate reviewable YAML without credentials or query strings. Require explicit endpoint opt-in. Preserve existing configuration. Explain missing code, tests, baseline coverage and incomplete setup.

Gate: exercise a fresh consumer outside the demo, duplicate endpoints, private hosts, aliases, dynamic URLs, malformed files, virtual environments, secrets, write methods and repeated initialization. Load generated YAML with the real parser. Verify no source execution or outbound requests. Test the installed CLI outside this checkout.

### 3. Autonomous repository repair

Build a tool-using LLM agent that explores unfamiliar Python repositories, traces affected dependencies, plans and applies multi-file repairs in isolation, verifies behavior, and reports the result to the developer without per-step guidance. Start with existing drift evidence. The current function-level workflow remains available.

Follow the [detailed milestones and release gates](docs/autonomous-agent.md). Begin with a held-out multi-package failure and a trusted verification boundary. A verified outcome requires independent evidence. Uncertain cases must produce a useful report.

#### Phase 3 implementation record

[Operator guide](docs/agent-guide.md) | [Live evaluation](docs/evaluations/freight.md)

| Stage | Implemented and tested | Remaining scope |
| --- | --- | --- |
| 3A | Freight replay with typed parser, mapper, legacy inputs and same-route decoy. Incorrect controls fail. | Compare with a live legacy fixer, beyond the dry-run baseline. |
| 3B | Immutable Python snapshot, WSL/Linux Bubblewrap runner, timeout, network and path checks. | Additional dependency recipes and platform coverage. |
| 3C | AST imports, aliases, re-exports, symbols, endpoint candidates and bounded reads. | Dynamic dispatch and precision/recall on independent repositories. |
| 3D | Groq-driven tool selection, plan revision, tool, time and input limits, cancellation and progress. | Durable resume, job deduplication, spend accounting and automatic event dispatch. |
| 3E | Multi-file in-memory edits, protected tests, syntax/import checks, review diff. | New regression test authoring and broader semantic scope validation. |
| 3F | Independent checks, original test rerun, fresh scan, stale evidence rejection. | Flaky suite handling, third-party runners and strict public API compatibility. |
| 3G | CLI run, status and report with Markdown, JSON and patch artifacts. | Remote delivery remains in phase 5. |
| 3H | One synthetic scenario, two live attempts with one verified candidate. | Repeated frozen-version trials across independent repositories. |

Windows Python 3.11 validation: the full suite passed 854 tests and skipped two opt-in sandbox tests. The expanded agent suite subsequently passed 26 tests including both real sandbox tests with DRIFTPILOT_SANDBOX_TEST=1. Counts overlap. Both runs emitted the existing Starlette deprecation warning. Ruff passed. The installed wheel produced an offline incident report from a separate checkout. Keep automatic publishing disabled.

### 4. Monitoring and evidence quality

Implement scheduled snapshots with sample history, confidence thresholds for optional fields and separate outage and schema events. Add OpenAPI comparison and provider preview headers. Extend the optional watcher to publish bounded, redacted shape events. Keep internal provider PR checks separate from scheduled external probes.

Gate: replay intermittent fields, pagination changes, timeouts, 401s and incompatible schema changes. Measure false alerts and missed changes against labelled fixtures. Confirm the watcher fails open and never records values. A failed observation must not replace a baseline.

### 5. GitHub automation

Package a reusable workflow with scheduled and manual triggers. Run checks with read access. Give only the publishing step permission to create a draft PR. Deduplicate by repository, contract change and affected consumer. Store reports, document a review and rollback process and update baselines only through reviewed changes.

Gate: test repeated runs, concurrent incidents, fork PRs without secrets, missing permissions and failed repairs in a disposable repository. Verify no unrelated files are staged, no automatic merge occurs and a second run updates the same incident.

### 6. MCP interface

Expose discovery, status, findings and repair preview from the same engine. Scope access to authorized workspaces. Separate tools that mutate files, call providers or publish changes and require explicit approval. Keep scheduling independent.

Gate: contract-test tool schemas and errors, path boundaries, cancellation, redaction and parity with CLI findings. Confirm read-only tools cannot execute repository code or initiate model calls.

### 7. Independent pilots and release

Use a separately maintained Python application, a provider sandbox and two cooperating internal services. Pin provider versions and label expected outcomes before testing. Compare discovery coverage, false positives, time to detection, verified repairs, review decisions and cost against a manual baseline.

Gate: publish measured results, limitations and reproduction steps. Verify wheels on supported Python versions and operating systems, upgrade from prior state and rollback. Do not claim untested platform support.

### 8. Team deployment

Introduce a least-privilege GitHub App, installation-scoped storage, worker queues and an internal service dependency graph. Show incident history and evidence in the dashboard. Provide retention, deletion and audit controls.

Gate: prove tenant isolation, installation revocation, webhook replay protection, retry idempotence and coordinated provider/consumer migrations. Pilot with one team before broader deployment.

## Scope and recovery

A phase can ship independently when its gate passes. Preserve previous commands and data while adding new entry points. If a gate fails, fix it or document the blocker and keep that feature out of automatic workflows. Production traffic interception and autonomous merging are outside this plan.
