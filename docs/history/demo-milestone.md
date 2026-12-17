# DriftPilot redevelopment plan

The first milestone is a reproducible local demonstration. A developer should be able to see which provider change affects which line of Python, inspect a proposed edit, and verify that a failed repair leaves the application unchanged.

## Status

Windows, Python 3.11.9. The initial suite reported 647 passes, 27 failures and
141 errors. The development dependencies now keep the FastAPI test client compatible
with HTTPX. The isolated non-e2e suite passed 809 tests. Comparison, CLI and diff
checks passed 56 tests. Model and CLI checks passed 82 tests.

The initial repaired Python 3.11 suite passed 818 tests, including the three-version ShipDesk scenario
with scripted chat responses. Starlette emitted one AnyIO deprecation warning.
The live Groq run with `openai/gpt-oss-120b` passed all 28 checks using
`fix --llm-only`. ShipDesk reproduced the v1 dispatch board after the v2 schema
and unit changes and the v3 authentication and pagination changes. Both repairs
passed the consumer tests and were committed on separate local demo branches.
This is a single successful run.

## Release verification

| Windows runtime | Local evidence |
| --- | --- |
| Python 3.10.21 | 812 non-e2e and 7 end-to-end tests passed in separate runs. |
| Python 3.11.9 | 818 tests passed before the credential change. Seven targeted checks passed afterward. The rebuilt wheel loaded a temporary key in isolation. |
| Python 3.14.7 | 819 tests passed with 805 warnings, including deprecations in FastAPI and Starlette. |

The [CI workflow](../../.github/workflows/tests.yml) builds and installs the wheel before
testing Python 3.10 through 3.14 on Windows and Ubuntu. Hosted runs, including
Python 3.12 and 3.13, are pending. The integration suite uses scripted chat
responses and requires no Groq credentials. The live demo remains a separate check.

## Delivery order

| Stage | Work | Evidence required to finish |
| --- | --- | --- |
| 1. Establish a baseline | Install in an isolated environment, run pytest and Ruff, then exercise PayFlow on a disposable copy. | Record Python version, commands, failures, exit codes and before/after file hashes. Separate existing failures from regressions. |
| 2. Check detection | Compare observed changes with actual consumer failures. Include optional fields, unrelated renames and unresolved reads. | Each fixture identifies the expected severity and affected location or explicitly records uncertainty. |
| 3. Separate responsibilities | Follow the [architecture guide](../architecture.md). Extract one workflow at a time where tests show a benefit. | Existing CLI flags, imports, report formats and saved baselines still work. |
| 4. Verify repairs | Exercise stale files, failed tests, partial fixes and invalid model responses. | Failed edits restore original bytes. Remaining findings stay visible. A baseline changes only on explicit acceptance. |
| 5. Improve the developer experience | Walk through first setup, reports, repair preview and the local demo. | A fresh checkout can demonstrate detection, rollback and a successful repair without a paid API key. |
| 6. Validate distribution | Build and install the wheel in a clean environment. Test supported Python versions and the example CI flow. | Publish a compatibility table with measured results and clearly mark untested integrations. |

## Scope decisions

Keep the Python CLI and offline workflow usable throughout. The local ShipDesk dashboard supports recorded inspection and live model runs. The saved recording remains independent of the latest run. Keep additional languages and protocols on the [original roadmap](plan.md).