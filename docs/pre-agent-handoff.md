# Where work paused before the agent pivot

This is the restart point for the original product roadmap. At the end of Phase 2 the next planned task was **monitoring and evidence quality**. It was Phase 3 at that time. Autonomous repository repair moved ahead of it, so monitoring is now **Phase 4**. No monitoring work should be inferred complete from the successful agent demo.

## What was already working

- The original CLI provided snapshots, source scanning, comparisons, reports, fixes, explicit baseline acceptance and local PR preparation. The project also had an HTTPX watcher and webhook support.
- The PayFlow and ShipDesk demos, dashboard, model-only repair demonstration, packaging checks and project test workflow were established. The project CI workflow runs DriftPilot's tests. The example consumer workflow is a separate starting point.
- Product Phase 1 extracted shared analysis for check and fix, including missing-contract evidence and a fresh usage scan.
- Product Phase 2 added discover, init and doctor. New configurations begin with probes disabled. The installed wheel detected a price rename in a separate catalog fixture.
- The earlier full run passed 831 tests. The expanded onboarding suite passed eight cases separately. The [demo milestone](history/demo-milestone.md) and [current plan](../plan.md) retain the historical results.

## Why work paused

Scanning four installed libraries found no supported direct calls. An SDK can hide requests behind wrapper methods. More probes would leave the function-level repair limitation unresolved, so the agent became the priority. The [agent handoff](agent-progress.md) tracks that work.

## Resume monitoring in this order

| Step | Deliverable | Test gate |
| --- | --- | --- |
| 4A | Append per-endpoint observations with timestamps, sample counts, source and contract fingerprints. Keep the approved baseline separate. | Duplicate observations are idempotent. A timeout, invalid JSON or failed authentication never replaces the baseline. |
| 4B | Distinguish intermittent fields, schema drift, authorization errors and provider outages. Expose confidence and uncertainty in reports. | Replay labelled fixtures and measure false alarms and missed changes. Missing evidence cannot be classified as safe. |
| 4C | Connect runtime shape observations to repository evidence. Support unresolved SDK or injected-client calls through explicit mappings. | The watcher fails open. Fixtures confirm sensitive payloads, headers and query values stay out of storage. |
| 4D | Compare OpenAPI revisions and preview headers where providers support them. Separate internal provider PR checks from external scheduled checks. | Exercise a backwards-compatible change, a breaking change and a provider with no specification. |
| 4E | Schedule bounded checks and emit deduplicated incidents with endpoint, revision, fingerprints and reproduction evidence. | Repeated and concurrent runs cannot create duplicate jobs. Confirm one incident can be consumed by the agent without changing the baseline. |

Start with tests for 4A in the contract and probe suites. Inspect `src/driftpilot/contract.py`, `probe.py`, `watch.py`, `comparison.py` and `engine.py`. Preserve `check --offline`, exit codes and explicit acceptance. Follow monitoring with GitHub automation, MCP, independent pilots and team deployment as described in the [master plan](../plan.md).
