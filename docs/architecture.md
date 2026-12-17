# How DriftPilot works

Use this guide to trace a finding through the current Python package under `src/driftpilot/`. The [plan](../plan.md) tracks future work.

| Question | Start here | Check against |
| --- | --- | --- |
| What can be requested? | config.py, probe.py | test_config.py, test_probe.py |
| What did the provider return? | shape.py, contract.py, watch.py | test_shape.py, test_contract.py, test_watch.py |
| What changed? | diff.py | test_diff.py |
| Which consumer reads are affected? | usage.py, classify.py | test_usage.py, test_classify.py |
| What will users and CI see? | cli.py, report.py | test_cli.py, test_report.py |
| Can an edit be kept? | fixers/__init__.py, fixers/edit.py and individual fixers | test_fixers.py, test_llm.py, test_groq.py |
| What goes into a review branch? | pr.py | test_agentic.py |

## Trace a payment change

Start with [PayFlow](../demo/provider/app.py) and its [billing consumer](../demo/consumer/billing.py). Follow the [end-to-end tests](../tests/test_e2e.py) across provider versions.

1. Snapshot captures the reference contract. Check compares a new observation with that reference.
2. The scanner supplies evidence about how a field is used. A number replacing a string can break concatenation while formatting still succeeds. Preserve unresolved reads in the report.
3. Fix proposes edits and runs the configured consumer tests. Check the resulting source, remaining findings and rollback outcome separately.
4. Accept promotes observations to baselines. Review the evidence before accepting because future comparisons depend on that reference.

## Proposed boundaries

Keep argument parsing, terminal output and exit codes in cli.py. Use the shared analysis engine for check and fix, with source scanning on each invocation. Keep classification independent of network and file access.

Keep rule-based and model-assisted proposals behind the same edit and verification path. Keep Git operations separate from local repair. Preserve existing import paths during extraction so the demos and installed clients can migrate independently.

## Repository entry points

The CLI calls discover, initialize and diagnose in src/driftpilot/onboarding.py.
These operate on the local repository. Only initialize writes configuration.
The engine module exposes analyze(cfg, baselines, observations) and
analyze_saved(cfg). Each returns comparison coverage, a fresh source usage
index and classified findings. Consumers must inspect missing observations,
missing baselines and index warnings before interpreting an empty finding list.
The CLI handles network observation, report generation and edits separately.


## Experimental agent

The [autonomous Python agent](autonomous-agent.md) has an opt-in [CLI preview](agent-guide.md).
The existing function replacement loop remains the compatibility path.
Repository exploration, tool selection and candidate revision belong to the
agent. Execution policy, independent validation and publication belong to the
controller. Broader monitoring follows in phase 4.
