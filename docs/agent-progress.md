# Agent progress and handoff

Updated 17 December 2026. The repository agent is an opt-in preview. [Setup](application-setup.md) | [Operator guide](agent-guide.md) | [Detailed gates](autonomous-agent.md) | [Product roadmap](../plan.md)

## What changed

The earlier fixer asks a model to rewrite individual functions. The separate agent command gives the model a choice of repository tools and an in-memory candidate. The existing fix commands and ShipDesk dashboard remain available. Their results are separate from the repository agent evaluation.

| Milestone | Working implementation | Pending |
| --- | --- | --- |
| 3A Evaluation | Freight fixture with a typed parser, mapper, same-route archive, legacy data and deliberately incorrect controls | Compare both approaches on the same incidents with live models. The original baseline was a dry run. |
| 3B Isolation | Python snapshot, hash checks, read-only Bubblewrap execution, cleared environment, network isolation, resource limits and fail-closed setup | Support reproducible dependencies, pytest, additional platforms and stronger execution isolation tests. |
| 3C Exploration | AST index, imports, aliases, endpoint matching, text search, symbol references and bounded file reads | Improve wrapper and dynamic dispatch coverage. Measure missed and unrelated files. |
| 3D Decisions | Groq action loop, planning, revisions, bounded retries, cancellation, tool progress and repeated-action detection | Durable resume, incident deduplication, spend tracking and event-triggered jobs. |
| 3E Repairs | Coordinated in-memory edits and module creation, protected tests, path and syntax checks, review patch | Broader semantic checks, public interface preservation and separate agent-authored regression tests. |
| 3F Verification | Reproduction, candidate rerun, independent suite, fresh scan and stale-input checks | Handle flaky suites, unrelated failures, multiple endpoints and unsupported unit semantics. |
| 3G Delivery | Local status, Markdown, JSON and patch artifacts | Remote review delivery and permission-scoped draft PRs in Phase 5. |
| 3H Generalization | One synthetic multi-package scenario evaluated live | Independent repositories, repeated frozen trials and published cost, latency, coverage and false-success measurements. |

## Evidence and limitations

The first Groq attempt stopped on a provider error. The second completed 23 actions in 383.81 seconds. It revised the mapper after a failed test, changed two files and passed one visible test and three independent checks. The archive client stayed unchanged. The controller rejected four plans that included protected tests. Rejection feedback and prompt wording changed after the live run.

The [evaluation record](evaluations/freight.md) links the exact diff and JSON trace. The generated patch assumes unknown units mean kilograms and changes the Parcel interface. Treat both as review risks. This result does not establish general reliability.

The Windows Python 3.11 full run passed 854 tests and skipped two isolation tests. A later expanded agent run passed 26 tests including both isolation cases. Counts overlap. The package was built and the offline CLI exercised from a separate checkout. Ruff passed. Starlette emitted a deprecation warning.

## Reproduce the offline checks

From a development checkout with the dev and llm extras installed:

```powershell
python -m pytest -q
python -m ruff check .
```

To include the real sandbox tests on a supported machine:

```powershell
$env:DRIFTPILOT_SANDBOX_TEST = "1"
python -m pytest -q -k "test_agent_"
Remove-Item Env:DRIFTPILOT_SANDBOX_TEST
```

## Next work in order

1. Add held-out tests for unsupported units, missing measurements and external callers of changed public types. Reject silent numeric corruption.
2. Add an isolated dependency recipe for a real Python application and verify that sensitive host state remains unavailable.
3. Freeze prompts and evaluate independent repositories with permission. Record blocked runs and false successes as well as successful repairs. Do not enable unattended publishing.
4. Resume [monitoring and evidence quality](pre-agent-handoff.md) with the agent consuming the same incident format.
