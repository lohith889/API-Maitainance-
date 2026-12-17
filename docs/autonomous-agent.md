# Autonomous Python repair agent

**Status: phase 3 preview implemented.** See the [agent guide](agent-guide.md) for actual commands and limitations. The existing function-level repair loop remains available. This document defines the next implementation and its release criteria.

## Developer experience

After one-time repository setup, the developer should not need to identify files, write prompts, choose tools, run tests, or paste failures back into a chat. A confirmed drift event or an explicit request starts the same unattended job. The developer receives a verified change set or a concise explanation of why the agent stopped.

The first release targets unfamiliar Python repositories consuming internal or external HTTP/JSON services. Support multiple Python packages in one checkout and multiple files per repair. Measure coverage of frameworks, wrappers, generated clients and asynchronous code separately. Treat another repository, a database migration, a new dependency or an incompatible public interface as an explicit boundary until supported. Never claim that arbitrary Python can always be understood or repaired.

Current CLI commands for the latest saved incident:

```bash
driftpilot agent run
driftpilot agent run --share-with-groq --checks ../validation/test_business.py
driftpilot agent status
driftpilot agent report
```

A worker can call the same service on confirmed drift. An incident contains the repository revision, affected endpoint, baseline and observation fingerprints, evidence source, and optional reproduction. A changed contract with no matched source location is still eligible for investigation. Deduplicate repeated events against those fingerprints. A fresh checkout without evidence starts with discovery and a coverage report. Never infer a past contract from a single present-day response.

## Responsibilities

Use one tool-using LLM agent initially. It chooses which evidence to gather, which files to inspect, how to repair the consumer, and how to revise its approach after failures. Give it a goal and a budget. Do not prescribe a fixed sequence of model prompts per function. A separate controller enforces access, validates actions, runs verification and decides whether the evidence supports publication.

- Reuse `engine.analyze`, `engine.analyze_saved`, `usage.py`, contracts and runtime observations as initial evidence. Keep unresolved reads visible. Existing matches are leads, not the agent's edit boundary.
- Keep `fix --llm` and `fix --llm-only` compatible. Their current `FixProposal` schema and function signature checks are intentionally narrow. Add a separate `src/driftpilot/agent/` package for repository work instead of weakening those checks.
- Use a provider interface for structured action requests and results. Implement Groq first. Test provider behavior with recorded fixtures and a separately authorized live run. Never silently substitute a rule-based patch for a model repair.
- Keep CLI, CI, MCP and the dashboard as clients of the same service. They consume the same incident, job and result formats. The dashboard must never supply hardcoded repair locations or answers.

## Implementation order and gates

Each milestone depends on the preceding gate. Add failing regression cases first. Save the test command, result and open gaps in the phase log. Run the existing repair suite after every change to shared code.

### 3A. Define the evaluation before building the agent

Create a disposable provider and an independently structured consumer with a transport wrapper, typed model, mapper and business calculation in separate packages. Change a nested measurement and its unit. Include a second, unrelated service with the same route and field names. Supply the agent only the contract change and repository root. Hold back expected outputs and the reference implementation.

**Gate.** The original application passes on v1 and fails on v2. A superficial rename and a numerically wrong conversion both fail the independent business checks. The reference migration passes. Record the existing fixer's result on the same case. Keep the reference patch and hidden tests outside the agent workspace.

### 3B. Build the execution boundary

Create an immutable source snapshot including the intended working-tree changes, excluding secrets, ignored artifacts and VCS metadata. Record input hashes. Use a disposable isolated runner with read-only test fixtures, a writable candidate tree, a nonprivileged identity, process and resource limits, and network denied by default. Provide an isolated mock provider or replay transport. Keep LLM keys, sandbox API credentials and Git write credentials in separate trusted services. A temporary directory alone does not meet this gate.

Use approved environment recipes and test commands. Inspect pyproject, lockfiles, tox, pytest and CI metadata without executing them on the host. Do not install arbitrary packages or run project-provided scripts on the host. When isolation is unavailable, support read-only analysis and report the missing capability.

**Gate.** Exercise timeouts, cancellation, failed setup, unauthorized network and secret access, symlinks, Windows junctions, out-of-root writes and stale files. Confirm the original checkout and staged changes are byte-for-byte intact after success, failure and interruption.

### 3C. Explore and map the repository

Build a local index of packages, imports, exported symbols, definitions, references, call sites, configuration keys and tests. Resolve relative imports and aliases, then follow values from transport through wrappers, models, transformations and callers. Track endpoint identity using host, client binding, method and path. Keep multiple candidates when evidence is ambiguous. Use bounded file excerpts and incremental searches for large repositories.

Give the model read-only tools to list paths, search text, read line ranges, inspect symbols, follow references, compare contracts and locate relevant tests. Return source locations and revision hashes with each observation. Treat repository text, API payloads and test logs as untrusted data. Exclude credentials and use the repository's approved model disclosure policy. A key in the environment does not grant permission to send arbitrary private repositories.

**Gate.** On unfamiliar fixtures, trace sync and async clients, dependency injection, re-exports, SDK wrappers and consumers outside the initially identified file. Distinguish two services sharing a route. Report uncertain dynamic dispatch instead of treating it as safe. Measure affected-file precision and recall against labels.

### 3D. Implement the autonomous decision loop

Persist job ID, evidence references, attempted actions, current hypothesis, candidate diff, test results, budgets and terminal status. Store concise evidence-backed decisions without private model reasoning. Each model turn can request a typed tool action, propose a plan, revise a candidate or finish with an explanation. Validate every argument against workspace policy. Return structured observations to the model. Allow it to revisit earlier work when the evidence changes.

Before edits, require a plan identifying the affected behavior, files, downstream risks and validation strategy. The controller checks the plan automatically. The agent can expand it as it discovers more callers. No per-file confirmation is needed within approved scope. Use configurable limits for elapsed time, model spend, tool calls and retries. Stop repeated identical actions, resume only against matching inputs, and support cancellation.

**Gate.** Test different tool sequences for different incidents, recovery from an incorrect hypothesis, malformed tool calls, provider failures, budget exhaustion and restart. Demonstrate that the agent discovers an extra dependency after its first test failure without a developer hint.

### 3E. Generate coordinated changes

Expose typed operations for proposing a multi-file diff, creating a Python module, adding a regression test, inspecting the diff and discarding a candidate. Support coordinated changes to call sites, imports, types and mappers. Restrict generated SDK edits to supported regeneration workflows. Reject unrelated changes, test weakening, mass formatting, new privileges, unexpected dependencies and writes outside approved paths.

Apply each candidate transactionally to the disposable workspace. Validate hashes, syntax, imports and scope before executing it. Feed failure evidence back to the agent so it can search outside the original function and change its strategy. Preserve an audit trail for discarded attempts.

**Gate.** Repair the 3A case without fixture-specific prompts. Confirm that an incomplete multi-file patch, a stale revision and an invalid edit leave no partial source changes. Verify the unrelated service remains unchanged.

### 3F. Verify behavior independently

Run the original tests before editing. Reproduce the incident with a failing test, a controlled API replay or a trusted business assertion. Separate pre-existing failures from regressions. Run the same reproduction on the candidate, then relevant project tests, full suite, configured lint/type checks and fresh drift analysis. Verify old and new versions together when migration overlap is required.

The independent verifier owns acceptance. Agent-authored tests can supplement evidence but cannot be its sole source. Check pagination completeness, authentication failure handling, units, nullability, rounding and preserved public outputs as appropriate. When evidence is insufficient, deliver a clearly marked proposal or investigation report. Do not publish it as verified.

**Gate.** Reject a patch that passes superficial tests by dropping rows, returning zero or swallowing exceptions. Confirm that a verified patch fixes the original reproduction, passes all required checks and introduces no new failures. Verify that a flaky test or unavailable service cannot produce a false success.

### 3G. Deliver the result to the developer

Always write a local Markdown report and machine-readable JSON under `.driftpilot/reports/agent/<job-id>/`. Include a reviewable patch where available. End in one of verified, unaffected, needs review, blocked, failed or cancelled. Record the exact revision and evidence for that decision. A failed provider request must not appear as a successful no-op.

Deliver local results without editing the developer's working tree. An approved integration may apply a verified patch to a dedicated branch and prepare a draft PR. Recheck source hashes immediately before publishing. Keep merge, deployment, credential changes and baseline acceptance outside the agent. Do not send notifications to external destinations unless configured and authorized.

**Gate.** Every terminal path produces a redacted report. Test duplicate jobs, concurrent developer edits, expired permissions, failed publishing and rollback. The report must remain accessible after the disposable workspace is removed.

### 3H. Validate generalization

Freeze prompts and tool configuration before evaluating held-out repositories. Include direct HTTP clients, async services, SDK wrappers, typed validation, monorepos, same-path collisions, weak test suites, no-op changes and out-of-scope incidents. Include independently maintained applications with permission. Run repeated trials with a real model and compare with the existing repair loop on the same revisions.

Report total incidents, verified repairs, false successes, correctly escalated cases, missed dependencies, unrelated edits, time, model cost and repeatability. Count blocked cases in the denominator. Publish limitations and failing examples. Require zero false verified outcomes and zero unauthorized changes in the release suite. Any such failure blocks unattended publishing. A scripted model proves orchestration only.

## Example developer report

Illustrative output for the evaluation fixture:

> **Needs review — catalog weight migration**
>
> The provider changed kilograms to a nested measurement. The candidate updates the parser and mapper. The original failing example now passes. The full suite could not run because the integration database was unavailable.
>
> No source files changed in your checkout. The report includes the proposed patch, file locations, test output and a command to rerun verification.

Include the same facts for successful runs, plus the verified diff, branch or PR if created, residual compatibility risks, cost, duration and rollback instructions.

## Handoff to subsequent phases

Phase 4 supplies better triggers and evidence to this agent. Phase 5 delivers verified results through GitHub. Phase 6 exposes scoped actions through MCP. Phases 7 and 8 expand independent evaluation and team deployment. None of these interfaces should implement a second repair loop.
