# DriftPilot original build plan

Updated 2026-12-16. This file is the overview: what we're building, in what order, and what changed from the original plan.

- **Detailed spec:** [CLAUDE.md](../../CLAUDE.md) holds the module interfaces, the classification table, and every test for every phase. Agents work from it. If the two files disagree, CLAUDE.md wins; fix plan.md.
- **User docs:** [README.md](../../README.md).

---

## 1. Goal

Build **DriftPilot**, a Python CLI for a gap that dependency tools like Dependabot miss: a third-party JSON/HTTP API can change its behaviour while your package versions stay the same. DriftPilot catches the four common cases:

- renamed response keys
- changed field types
- auth moving from a query parameter to a header
- changed pagination

It then decides which changes break *this* codebase and patches the mechanical ones, keeping a patch only if the project's own tests pass.

**v1 is done when** the PayFlow demo runs end to end on Windows, macOS and Linux, and the full test suite and `ruff` pass:

- **v2 drift** (key rename + type change): rated BREAKING, auto-fixed, and the consumer's tests pass.
- **v3 drift** (auth move + pagination change): rated BREAKING. The auth fix is applied, then rolled back because the pagination change still fails the tests, and the report shows a pagination suggestion. With `--llm`, Claude drafts the pagination rewrite, kept only if the tests pass.

## 2. How it works

```text
snapshot  probe endpoints → baseline contract (field paths + types + presence, status, auth placement, pagination)
scan      read Python source (AST) → call sites, fields read, how they are used, auth & pagination sites
check     probe again → diff vs baseline → classify each change BREAKING / RISKY / SAFE for this code → report
fix       auto-fix (rename key, coerce type, move auth) → re-scan + run tests → keep, or roll back everything
accept    observed contract becomes the new baseline; the old one goes to history/
watch     optional runtime httpx hook: logs drift seen in real traffic, never raises, never logs values
```

## 3. Project layout

Legend: `+` new since the original plan · `~` changed from the original plan · no mark = as originally planned

```text
pyproject.toml        ~ deps: httpx, typer, rich, pyyaml, pydantic
                        extras: demo(fastapi, uvicorn) · dev(pytest, ruff, fastapi, uvicorn) · llm(anthropic)
README.md             ~ why → how, quickstart, demo, config & CLI reference, safety, limitations
CLAUDE.md             + build spec for agents: rules, interfaces, phases, tests, progress, decisions
plan.md               + this overview
.gitignore            +
src/driftpilot/
  __init__.py         + __version__
  __main__.py         + enables `python -m driftpilot`
  config.py           ~ pydantic models for driftpilot.yaml; ${ENV} interpolation; secrets as SecretStr;
                        webhook endpoints (samples + handler)
  shape.py            ~ JSON → path → TypeInfo{type_counts, item_count, example_hashes}; presence derived; merge
  contract.py         ~ Contract per endpoint (shape, status, error, auth, pagination);
                        .driftpilot/{baseline,observed,history}/; accept
  probe.py            ~ canary prober: GET/HEAD only by default; auth fallback on 401/403;
                        pagination detection (page / cursor / link / offset); secrets never leak
  diff.py             ~ old vs new contract → Change list; collapse removed objects;
                        rename heuristic with confidence; pagination changes folded into one finding
  usage.py            ~ AST scanner: call sites, field reads with access + usage context, exact byte spans,
                        auth & pagination sites, same-module flow (returns / params / append / extend)
  classify.py         ~ Change × usage → BREAKING / RISKY / SAFE via a 20-row table; untraceable → RISKY;
                        fix plan auto | assisted | none
  fixers/
    __init__.py       + run_fix (plan → apply → re-scan → tests → keep or roll back), attach_suggestions
    edit.py           ~ byte-range splice engine: hash-checked, all-or-nothing, rollback, unified patch
    rename_key.py       auto fix
    type_coerce.py      auto fix (wraps str() / int() / float())
    auth_move.py        auto fix (query ↔ header)
    pagination.py       suggestion only
    llm.py            ~ opt-in (--llm); structured output; same verification gate
  report.py           ~ rich terminal output + drift-report.md + drift-report.json (redacted, deterministic)
  watch.py            ~ instrument(httpx.Client / AsyncClient): fail-open, dedup, events.jsonl;
                        observe() for webhook payloads
  cli.py              ~ snapshot | scan | check | fix | accept · exit codes 0 / 1 / 2
demo/
  provider/app.py     PayFlow fake API with v1 / v2 / v3 behaviour + POST /__admin/version
  consumer/billing.py ~ exact source fixed in CLAUDE.md §5.2 (golden tests depend on its line numbers)
  consumer/test_billing.py
  consumer/pytest.ini + makes the consumer its own pytest project
  driftpilot.yaml
  run_demo.py         ~ replaces run_demo.sh; cross-platform; copies the consumer to demo/.work/
examples/github-workflow.yml   daily check → fix → PR with gh (example only, not run here)
tests/                ~ conftest.py + 15 test files (see §4)
```

**Test files.**
- From the original plan: `conftest.py`, `test_shape.py`, `test_diff.py`, `test_usage.py`, `test_fixers.py`, `test_watch.py`, `test_llm.py`, `test_e2e.py`.
- Added: `test_config.py`, `test_contract.py`, `test_provider.py`, `test_probe.py`, `test_demo_consumer.py`, `test_classify.py`, `test_report.py`, `test_cli.py`.

## 4. Phases

Phases run one at a time, in order. In each phase the agent writes the listed tests first, implements, and runs the gate. A phase is done only when:

- its tests pass
- the **whole** suite passes, earlier phases included
- `ruff check .` is clean

The agent then ticks the phase in CLAUDE.md §8 and stops to report. The full test list for each phase is in CLAUDE.md §7. The size column is a rough relative estimate.

| # | Phase | Builds | Tests (written first) | Done when, key checks | Size |
|---|---|---|---|---|---|
| 0 | Scaffold & config | `pyproject.toml`, package skeleton, `config.py`, CLI stubs | `test_config.py` | Config loads with defaults; `${ENV}` works; errors name the bad field; the secret never appears in repr; `python -m driftpilot --help` works | S |
| 1 | Shapes & contracts | `shape.py`, `contract.py` | `test_shape.py`, `test_contract.py` | Path grammar, presence, merging; `"1001"` and `1001` hash the same; no raw values stored; contract files byte-identical across saves; accept moves the old baseline to history | S |
| 2 | Provider, prober, `snapshot` | `demo/provider/app.py`, demo consumer + config, `probe.py`, `snapshot` | `test_provider.py`, `test_probe.py` | v1 contract (3 pages, page-style pagination, query auth); v3 auth move and cursor pagination detected; POST endpoints never probed; secret never leaked; `snapshot` writes the baseline | M |
| 3 | Diff engine | `diff.py` | `test_diff.py` | v1 → v2 is exactly {rename `amount` with confidence ≥ 0.7, type change `number`, `memo` removed, `currency` added}; v2 → v3 is exactly {auth change, pagination change with its field changes folded in}; no values in any change | M |
| 4 | Usage scanner A | `usage.py` (single scope); checks the demo files from Phase 2 | `test_usage.py`, `test_demo_consumer.py` | Call-site matching (URL variants, path templates, methods); reads and their usage contexts; byte-exact spans in CRLF and non-ASCII files; auth and pagination sites; the consumer works on v1 and breaks on v2 and v3 | L |
| 5 | Usage scanner B | interprocedural flow within a module | `test_usage.py` (additions) | Values tracked through returns, parameters, `extend` and `append`; calls into first-party modules become unresolved; the golden scan of `billing.py` matches | L |
| 6 | Classify, report, `scan` / `check` / `accept` | `classify.py`, `report.py`, three CLI commands | `test_classify.py`, `test_report.py`, `test_cli.py` | Every table row tested; untraceable usage becomes RISKY; demo v2 gives 2 BREAKING (auto) + 2 SAFE; reports are deterministic and redacted; exit codes 0 / 1 / 2 | M |
| 7 | Fixers & `fix` | `fixers/*`, `fix` | `test_fixers.py` | Byte-exact splices; all-or-nothing with hash check and rollback; exact outputs for rename / coerce / auth-move; v2 fixed end to end; v3 rolls back and shows the suggestion | L |
| 8 | Watcher & webhooks | `watch.py`, webhook handler seeding, `check --events` | `test_watch.py` | One event per distinct drift; fails open on every error; no values logged; async client supported; webhook `observe()` works | M |
| 9 | Claude-assisted fixes | `fixers/llm.py`, `fix --llm` | `test_llm.py` (fake client) | Never called without `--llm`; request shape (`claude-opus-5-5`, refusal fallback, structured output); secrets redacted; bad proposals rejected; rollback when tests fail | M |
| 10 | E2E demo, CI example, docs | `run_demo.py`, `test_e2e.py`, workflow example, README pass | `test_e2e.py` | Full v1 → v2 → v3 flow with exact exit codes against a live local server; demo sources untouched; no secret in any artifact; `run_demo.py --non-interactive` exits 0 | M |

**Running a phase:**
1. Start a fresh agent session and say: *"Do the next phase in CLAUDE.md."*
2. The agent writes the tests, implements, runs the gate, ticks §8, and reports. It does not commit unless asked.
3. Review the report (and the diff, if the folder is a git repo), then start the next phase.
4. If an agent proposes changing the spec, decide first. Accepted changes go into CLAUDE.md §9, and into this file if the phases or the layout change.

## 5. Demo storyline (PayFlow)

| Stage | What the provider changes | What DriftPilot does |
|---|---|---|
| v1 | Baseline: `amount`, `number: "1001"`, `memo`, `?api_key=`, `?page=` + `has_more` | `snapshot` records the contract. The consumer's tests pass. |
| v2 | `amount` → `amount_due`, `number` becomes an int, `memo` removed, `currency` added | `check` reports 2 BREAKING + 2 SAFE (exit 1). `fix` renames the key and wraps `str(...)`, and the tests pass. `check` then exits 0, and `accept` adopts v2. |
| v3 | Auth moves to `Authorization: Bearer`; pagination moves to `cursor` / `next_cursor` | `check` reports 2 BREAKING. `fix` applies the auth fix, but the tests still fail on pagination, so it rolls back everything (exit 1) and the report shows a pagination suggestion. `fix --llm` can finish the job, still behind the tests. |

## 6. Changes from the original plan

| Area | Original plan | Updated plan | Why |
|---|---|---|---|
| Demo runner | `run_demo.sh` | `run_demo.py` | The dev machine is Windows; Python runs everywhere |
| Fix safety | Byte-offset splice engine | Re-scan in the same process and check each file's SHA-256 before every splice; all-or-nothing; roll back if tests fail; edit only under `code.paths` | Offsets saved from an earlier scan would corrupt files that changed since |
| Usage analysis | Field paths read, usage context | Plus how each value is used (concatenated, formatted, arithmetic, compared…), exact byte spans, and tracking within a module; untraceable reads are flagged | Severity and the type fix depend on use: str → int is SAFE in `f"{n}"` but BREAKING in `"INV-" + n` |
| Classification | BREAKING / RISKY / SAFE | An explicit 20-row decision table; anything untraceable is RISKY, never SAFE | Predictable and testable; unknown usage should never look safe |
| Shape model | `types, count, presence, example_hashes` | `type_counts` + `item_count`; presence is derived | Merging samples becomes exact addition |
| Pagination | Detection in the prober | Related field changes fold into one `pagination_changed` | One provider change should give one finding, not four |
| Probing | Configured auth, then alternative placements | Plus GET/HEAD only by default, caps on pages and auth attempts, delays, secret-safe error text | A canary prober must be harmless |
| Privacy | Not covered | Secrets redacted everywhere; example values stored only as hashes; the watcher logs no bodies, query strings or headers | Reports end up in PRs and CI logs |
| Webhooks | Not covered | Webhook endpoints built from sample payloads, plus `observe()` and handler-based usage | The problem statement names webhook failures |
| CLI | 5 commands | Plus exit codes 0 / 1 / 2, `--fail-on`, `--offline`, `--dry-run`, `--events` | CI needs predictable exit codes |
| LLM fixer | `llm.py` | Opt-in `--llm`; structured output; `claude-opus-5-5` with server-side refusal fallback; same test gate | Model output is never applied unverified |
| Tests | 7 test files, unphased | 15 test files, written first in each phase; no internet; in-process provider | The prober, classifier, contracts and CLI had no tests in the original list |
| Phasing | Not covered | 11 gated phases, with the usage scanner split in two | The scanner is the riskiest module |

## 7. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Python is dynamic, so the usage scanner misses or misreads usage | A fixed list of supported patterns; everything else becomes unresolved and therefore RISKY; a golden test on the demo; two phases for the scanner |
| The rename heuristic pairs unrelated fields | A confidence score, with auto-fix only at ≥ 0.7; tests for unrelated pairs and for low-confidence renames |
| A dependency doesn't support Python 3.14 (the dev machine) | The Phase 0 gate installs and imports everything; the target is Python 3.10+; `ast.Constant` only |
| Windows quirks: paths, CRLF, subprocess quoting | Edits on bytes, `sys.executable`, `pathlib`, a `{python}` placeholder in the test command, CRLF and non-ASCII tests |
| Flaky e2e tests (server start-up, ports) | A free port, a health-check wait with a timeout, the server stopped in `finally`, and an `e2e` marker to run them separately |
| A fix breaks user code | All-or-nothing edits, a re-scan check, the project's tests as a gate, and `--dry-run` to preview the patch |
| LLM output is wrong, or the LLM is unavailable | Opt-in only; the proposal must be the same function and must parse; re-scan plus tests; unavailability is reported cleanly |
| Scope creep | One phase at a time; extras go to the roadmap |

## 8. Out of scope for v1 (roadmap)

- Preview probing: send the provider's "next version" header to catch breakage before it ships.
- Runtime watchers for `requests` and `aiohttp`.
- A TypeScript usage scanner.
- Importing an OpenAPI spec as the baseline.
- GraphQL, gRPC and XML APIs.
