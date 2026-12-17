# CLAUDE.md: DriftPilot build spec

This file records the original build specification. See the [current plan](plan.md) for redevelopment priorities. [README.md](README.md) describes the product for its users, and the [original plan](docs/history/plan.md) summarizes the initial build. This file says what to build, in what order, how the modules talk to each other, and which tests prove each phase is done. Agents work from this file.

Sections: 1 Mission · 2 Rules for agents · 3 Environment · 4 Interfaces · 5 Demo scenario · 6 Safety invariants · 7 Phases · 8 Progress · 9 Decisions log

---

## 1. Mission

DriftPilot detects behavioural drift in third-party JSON/HTTP APIs: renamed keys, type changes, auth placement moves, pagination changes. It decides whether each change breaks *this* codebase by tracing how the Python code reads the responses, and it applies fixes only after they are verified. The problem statement is in README "Why".

## 2. Rules for agents (read before every phase)

1. **Find the current phase.** It is the first unchecked phase in §8. Work on that phase only and don't start the next one, even if time is left.
2. **Read the phase in §7 and every interface it touches in §4–§6.** The interfaces are contracts between phases: implement names, fields and signatures exactly as written. You may add private helpers and optional keyword parameters. Do not rename or remove anything specified.
3. **Write the phase's tests first**, as listed. You may parametrize them or make their assertions stricter, never weaker. Run them and watch them fail, then implement until they pass.
4. **Never delete, skip, xfail or weaken a test from an earlier phase.** If you believe a spec or an earlier test is wrong, stop and tell the user what is wrong, why, and what change you propose. Once the user accepts a change, record it in §9 and update the spec text.
5. **Gate.** A phase is done only when every command in its Gate passes, including the full suite (`python -m pytest -q` and `ruff check .`). Paste the summary lines of that output into your report.
6. **Finish.** Tick the phase in §8, add any deviations to §9, then stop and report to the user: what you built, the test results, any deviations, and open questions. Do not commit unless the user asks.
7. **No internet in tests.** Allowed: in-process ASGI through `fastapi.testclient.TestClient`, `httpx.MockTransport`, and, in e2e tests only, a uvicorn subprocess bound to `127.0.0.1`. No real API keys and no real Anthropic calls in tests.
8. **Cross-platform.** The dev machine runs Windows 11 with Python 3.14; the target is Python 3.10 or later.
   - Use `pathlib`, and open text files with `encoding="utf-8"`.
   - Read and edit source files as **bytes**.
   - Start subprocesses with `sys.executable`, never a bare `python`.
   - Required flows must not depend on shell scripts, file permission bits or `fork`.
   - Use `ast.Constant` only. `ast.Str`/`ast.Num` were removed from Python.
9. **Dependencies** are limited to those in §3. If you need another one, ask the user.
10. **Safety invariants (§6) hold in every phase.** Each has tests; keep them green.
11. **User-visible changes go into README.md in the same phase.** That covers CLI flags, outputs and config keys. If an accepted change alters the phases or the project layout, update plan.md too.

## 3. Environment & commands

Setup, once (PowerShell shown; in Git Bash use `source .venv/Scripts/activate`):

```text
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,demo]"
```

Daily:

```text
python -m pytest -q                      # whole suite
python -m pytest -q tests/test_diff.py -k rename
python -m pytest -q -m "not e2e"
ruff check .                             # ruff check . --fix  for import order
python -m driftpilot --help
```

`pyproject.toml` (written in Phase 0):

- Build backend: hatchling, src layout (`src/driftpilot`), version `0.1.0`, `requires-python = ">=3.10"`.
- Runtime dependencies: `httpx>=0.27`, `typer>=0.12`, `rich>=13`, `pyyaml>=6`, `pydantic>=2.7`.
- Extras:
  - `demo` = `fastapi>=0.115`, `uvicorn>=0.30`.
  - `dev` = `pytest>=8`, `ruff>=0.6`, `fastapi>=0.115`, `uvicorn>=0.30`. The tests use the demo provider.
  - `llm` = `anthropic`.
- Console script: `driftpilot = "driftpilot.cli:app"`. Also add `src/driftpilot/__main__.py` so `python -m driftpilot` works.
- pytest: `testpaths = ["tests"]`, `pythonpath = ["."]` (so `demo.provider.app` imports), marker `e2e`.
- ruff: `line-length = 100`, `target-version = "py310"`, lint `select = ["E", "F", "I", "B"]`, `extend-exclude = ["demo/.work"]`.

## 4. Architecture & interfaces

### 4.1 Module map

```text
config ─┬─► probe ─► contract(shape) ─► diff ─┐
        └─► usage ────────────────────────────┴─► classify ─► report
                                                     └─► fixers (edit, rename_key, type_coerce, auth_move, pagination, llm)
watch reuses shape + diff · cli wires everything
```

Imports go in one direction only. Lower modules never import higher ones.

Order: `config`, `shape` → `contract` → `probe`, `diff` → `usage` → `classify` → `report`, `fixers` → `watch` → `cli`.

`usage` imports only `config` and the path helpers in `shape`.

### 4.2 Field path grammar (shared by shape, diff, usage, fixers)

- `$` is the document root.
- **Object keys.** A key matching `^[A-Za-z_][A-Za-z0-9_]*$` is written `.key`. Any other key is written `["key"]`, quoted with `json.dumps`. Examples: `$.data`, `$["x-rate"]`, `$["a.b"]`.
- **Array elements.** `[]` means "any element", so all elements of an array share one path: `$.data[]`, `$.data[].amount`, `$[]` (a root array), `$.m[][]` (nested arrays).
- `shape.py` owns the helpers below. Everyone uses them; no ad-hoc string slicing.
  - `child_key(parent, key)`
  - `child_item(parent)`
  - `parent_path(path) -> str | None` (None for `$`)
  - `last_segment(path) -> str | None` (the key name, `"[]"`, or None for the root)
  - `is_descendant(path, ancestor) -> bool` (strict)

### 4.3 `config.py`

All models are pydantic v2 with `extra="forbid"`, so typos fail loudly.

```python
class AuthPlacement(BaseModel):
    placement: Literal["query", "header"]
    name: str
    scheme: str | None = None            # header only: sends f"{scheme} {secret}"

class AuthConfig(BaseModel):
    value: SecretStr | None = None       # None = unauthenticated
    placement: Literal["query", "header"] = "header"
    name: str = "Authorization"
    scheme: str | None = None
    alternatives: list[AuthPlacement] = [  # tried in order only after a 401/403
        {header Authorization scheme Bearer}, {header X-API-Key}, {query api_key}, {query access_token}]

class EndpointConfig(BaseModel):
    id: str                              # ^[a-z][a-z0-9_]*$, unique within its API
    kind: Literal["http", "webhook"] = "http"
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    path: str | None = None              # required for http, e.g. "/invoices/{id}"
    path_params: dict[str, str] = {}
    params: dict[str, str | int | float | bool] = {}
    headers: dict[str, str] = {}
    pagination: Literal["auto", "none"] = "auto"
    probe: bool = True
    samples: list[Path] = []             # webhook only, >= 1 required; relative to the config dir (made absolute by load_config, see D17)
    handler: str | None = None           # webhook only: "relative/file.py:function"

class ApiConfig(BaseModel):
    base_url: str
    timeout_s: float = 10.0
    auth: AuthConfig = AuthConfig()
    endpoints: list[EndpointConfig]

class ProbeSettings(BaseModel):
    max_pages: int = 3                   # >= 1
    max_array_items: int = 50
    delay_s: float = 0.2
    allow_unsafe_methods: bool = False
    store_examples: bool = True

class CodeConfig(BaseModel):
    paths: list[Path]                    # made absolute, relative to the config dir
    exclude: list[str] = []              # globs on posix-style paths relative to the config dir

class VerifyConfig(BaseModel):
    test_command: str | None = None      # "{python}" → sys.executable (double-quoted if it contains spaces)
    timeout_s: float = 600

class LLMConfig(BaseModel):
    provider: Literal["anthropic", "groq"] = "anthropic"   # D89
    model: str = "claude-opus-5-5"       # a groq config that names no model gets "openai/gpt-oss-120b"
    max_tokens: int = 16000
    attempts: int = 1                    # 1-5: model retries after a rollback (D90)

class DriftConfig(BaseModel):
    version: Literal[1]
    state_dir: Path = Path(".driftpilot")  # made absolute, relative to the config dir
    apis: dict[str, ApiConfig]           # key = API name, ^[a-z][a-z0-9_]*$
    probe: ProbeSettings = ProbeSettings()
    code: CodeConfig
    verify: VerifyConfig = VerifyConfig()
    llm: LLMConfig = LLMConfig()
    config_dir: Path                     # set by load_config; YAML must not set it
    def secret_values(self) -> set[str]  # every non-empty auth value (used by redaction)
    def resolved_test_command(self) -> str | None
    def endpoint(self, api: str, endpoint_id: str) -> EndpointConfig

class ConfigError(Exception): ...        # message names the dotted field, e.g. "apis.payflow.auth.placement: ..."
def load_config(path: str | Path) -> DriftConfig
def interpolate_env(obj, environ=os.environ)  # ${VAR} and ${VAR:-default} inside any YAML string
```

- Interpolation runs on raw YAML strings **before** validation.
- A missing `${VAR}` with no default raises a `ConfigError` that names `VAR`.

### 4.4 `shape.py`

```python
JsonType = Literal["null", "bool", "int", "float", "str", "object", "array"]

class TypeInfo(BaseModel):
    type_counts: dict[JsonType, int]     # times each type was seen at this path
    item_count: int = 0                  # arrays: total elements inspected here
    example_hashes: list[str] = []       # scalars only; unique, sorted, at most 8
    types -> frozenset[str]              # property: keys of type_counts
    count -> int                         # property: sum of type_counts

class Shape(BaseModel):
    samples: int                         # documents merged into this shape
    paths: dict[str, TypeInfo]
    def presence(self, path: str) -> float

def infer_shape(doc, *, store_examples: bool = True, max_array_items: int = 50) -> Shape
def merge_shapes(*shapes: Shape) -> Shape  # sums counts, item_count and samples; unions hashes (sorted, first 8)
def example_hash(value) -> str | None    # sha256(normalized).hexdigest()[:12]; None for null/object/array
```

- **Bool vs int.** Check `bool` before `int`, because Python's bool is an int.
- **Floats.** JSON `2.0` parses as a float and its type is `float`.
- **Hash normalization:**
  - str: the string itself
  - bool: `"true"` / `"false"`
  - int: `str(v)`
  - float: `str(int(v))` if the value is integral, else `repr(v)`
  - So `"1001"` and `1001` hash the same, which lets renames be detected even when the type also changed.
- **Presence:**
  - The root is 1.0.
  - `X.key` is `count(X.key) / type_counts["object"]` of `X`, or 0 if `X` was never an object.
  - `X[]` is 1.0 if `item_count(X) > 0`, else 0.
- **Array cap.** Only the first `max_array_items` elements of each array instance are inspected, and `item_count` counts inspected elements.

### 4.5 `contract.py`

```python
class AuthObservation(BaseModel):
    placement: Literal["none", "query", "header"]
    name: str | None = None
    scheme: str | None = None

class PaginationInfo(BaseModel):
    style: Literal["none", "page", "offset", "cursor", "link"]
    request_param: str | None = None     # "page", "cursor", "offset", "page_token"
    response_field: str | None = None    # a field path ("$.has_more", "$.next_cursor") or "header:Link"

class Contract(BaseModel):
    schema_version: Literal[1] = 1
    api: str
    endpoint_id: str
    method: str
    path: str | None                     # None for webhooks
    status: int | None                   # None = unreachable
    error: Literal["auth_failed", "connection_error", "http_error", "non_json"] | None = None
    shape: Shape
    auth: AuthObservation
    pagination: PaginationInfo
    sample_count: int                    # pages fetched, or webhook samples
    observed_at: str                     # ISO-8601 UTC, e.g. "2026-12-16T09:30:00Z"

class ContractError(Exception): ...
class ContractStore:
    def __init__(self, state_dir: Path): ...
    def path_for(self, kind: Literal["baseline", "observed"], api: str, endpoint_id: str) -> Path
    def save(self, kind, contract: Contract) -> Path
    def load(self, kind, api: str, endpoint_id: str) -> Contract | None
    def all(self, kind) -> list[Contract]          # sorted by (api, endpoint_id)
    def accept(self, api=None, endpoint_id=None, *, now: datetime | None = None) -> list[Path]
```

`accept`: for each matching observed contract, move the current baseline (if one exists) to `history/<YYYYMMDDTHHMMSSZ>/<api>/<endpoint_id>.json`, then move the observed contract to `baseline/`. The observed file is removed.

State layout:

```text
<state_dir>/baseline/<api>/<endpoint_id>.json          # commit
<state_dir>/history/<stamp>/<api>/<endpoint_id>.json   # commit
<state_dir>/observed/<api>/<endpoint_id>.json          # last probe   (gitignored)
<state_dir>/reports/drift-report.md|.json, fix.patch   # (gitignored)
<state_dir>/usage.json, events.jsonl                   # (gitignored)
```

- **Serialization.** `json.dumps(c.model_dump(mode="json"), sort_keys=True, indent=2, ensure_ascii=False) + "\n"`, written as UTF-8 with `\n` newlines on every OS. Equal contracts produce byte-identical files.
- Loading an unknown `schema_version` raises `ContractError`.

### 4.6 `probe.py`

```python
@dataclass
class ProbeResult:
    contract: Contract
    requests_made: int
    auth_attempts: list[str]   # e.g. ["query:api_key → 401", "header:Authorization(Bearer) → 200"]; never the secret

def make_client(api: ApiConfig) -> httpx.Client   # base_url, timeout, User-Agent "driftpilot/<version>"
def probe_endpoint(api_name: str, api: ApiConfig, ep: EndpointConfig, settings: ProbeSettings,
                   *, client: httpx.Client, sleep=time.sleep) -> ProbeResult
def probe_all(cfg: DriftConfig, *, only_api=None, only_endpoint=None, client_factory=None) -> list[ProbeResult]
def snapshot_webhook(api_name: str, ep: EndpointConfig, settings: ProbeSettings) -> Contract  # shape from sample files
```

`probe_all` looks up `make_client` through the module **at call time**, so tests can monkeypatch `driftpilot.probe.make_client`.

**Endpoint selection.** Skip endpoints with `probe: false`, `kind: webhook`, or an unsafe method (unless `allow_unsafe_methods`), and log the skipped ids. Only GET and HEAD count as safe.

**Requests.** Substitute `path_params` into the path. The query is `ep.params` and the headers are `ep.headers`.

**Auth.**
1. Send the configured placement first.
2. On a 401 or 403 with a secret set, try each `alternatives` entry that differs from the configured one, in order, and stop at the first 2xx. Allow at most 6 attempts in total.
3. Record the winning placement in `contract.auth`.
4. If nothing succeeds, record `error="auth_failed"`, the status of the configured attempt, and an empty shape.

**Other failures.**
- Any other non-2xx: `error="http_error"`, status recorded, empty shape.
- Connection error or timeout: `status=None`, `error="connection_error"`.
- A 2xx response that isn't JSON: `error="non_json"`.

**Pagination.** Only when `pagination: auto` and the first body is a JSON object. The first matching rule wins:

| Rule | Detected when | style | request_param | response_field | How the next page is fetched |
|---|---|---|---|---|---|
| a | `Link` header has `rel="next"` | link | none | `header:Link` | follow that URL |
| b | top-level `next_cursor`, `next_page_token` or `cursor` holds a str or null | cursor | `cursor` (`page_token` for `next_page_token`) | path of that key | send request_param = value until it is null |
| c | top-level `has_more` is a bool, and `page` is in `ep.params` or is a top-level key | page | `page` | `$.has_more` | page + 1 while `has_more` |
| d | top-level numeric `offset` plus `limit` or `total` | offset | `offset` | `$.offset` | offset += length of the first top-level list |
| e | none of the above | none | | | |

- Fetch at most `max_pages` pages in total, the first included, and sleep `delay_s` between requests.
- Merge the shapes of all pages. `sample_count` = pages fetched.

**Secrets.** The secret goes only into the outgoing request. Sanitize exception messages: httpx errors include the URL and its query string.

### 4.7 `diff.py`

```python
ChangeKind = Literal["field_added", "field_removed", "field_renamed", "type_changed", "became_nullable",
                     "presence_dropped", "status_changed", "auth_changed", "pagination_changed",
                     "endpoint_unreachable"]

class Change(BaseModel):
    id: str            # sha1("|".join([api, endpoint_id, kind, path or "", new_path or "",
                       #   json.dumps(old, sort_keys=True), json.dumps(new, sort_keys=True)])).hexdigest()[:12]
    api: str
    endpoint_id: str
    kind: ChangeKind
    path: str | None = None        # field path (the old path, for renames)
    new_path: str | None = None    # renames only
    old: Any = None                # sorted type list / status / auth dict / pagination dict
    new: Any = None
    confidence: float = 1.0        # renames: heuristic score
    details: dict[str, Any] = {}   # e.g. {"folded": [...]}, {"type_change": {...}}

def diff_contracts(old: Contract, new: Contract) -> list[Change]
```

A `Change` never contains example values or hashes. Only paths, type names, statuses, auth placements and pagination dicts go in.

Rules, applied in order:

1. **Unreachable.** If `new.status is None` or `new.error` is set, emit exactly one `endpoint_unreachable` change, with old = `old.status` and new = `{"status": …, "error": …}`. Stop there.
2. **`status_changed`** when both statuses are non-null and differ.
3. **`auth_changed`** when the `auth` (placement/name/scheme) differs. old and new are the auth dicts.
4. **`pagination_changed`** when the `pagination` dicts differ.
5. **Field diff, for each path P.**
   - *removed*: P is in old but not in new, and P's parent is present in new with the right container type. That means an object for a key child, or an array with `item_count > 0` for a `[]` child.
   - If the parent is missing in new, the parent's own change covers P.
   - If the parent array has `item_count == 0` in new, there is no information: skip P and all its descendants.
   - *added*: the mirror image of removed.
   - *Collapse*: drop a removed/added change when an ancestor was also removed/added.
   - *type_changed*: P is on both sides and the non-null type sets differ (both non-empty). old and new are sorted lists without `"null"`.
   - *became_nullable*: `"null"` appears in new types but not in old.
   - *presence_dropped*: old presence ≥ 0.99 and 0 < new presence < 0.99.
6. **Rename heuristic**, over removed × added pairs with the same parent.
   - The types must be compatible: equal non-null type sets, or at least one shared example hash.
   - `score = 0.6·jaccard(hashes) + 0.3·name_sim + 0.1·[exactly one removed and one added under this parent]`
     - jaccard is 0 if either side has no hashes.
     - `name_sim` = 1.0 if one name contains the other (case-insensitive); otherwise the `difflib.SequenceMatcher` ratio if it is ≥ 0.5; otherwise 0.
   - Match greedily, highest score first, using each key once.
   - Compare thresholds against `round(score, 2)`; float sums such as 0.3 + 0.1 must not flip a threshold.
   - A rounded score ≥ 0.4 turns the pair into one `field_renamed` with `confidence = round(score, 2)`.
     - If the types also differ, set `details["type_change"] = {"old": [...], "new": [...]}`.
     - Children of a renamed object collapse into the rename.
   - Auto-fix threshold, used by classify: confidence ≥ 0.7.
7. **Pagination folding.** When a `pagination_changed` change exists, move these field changes into its `details["folded"]` instead of reporting them separately:
   - changes whose path equals the old or new `response_field`
   - changes to the top-level keys `page`, `has_more`, `next_cursor`, `next_page_token`, `cursor`, `offset`, `next`
8. **Sort** by (api, endpoint_id, the kind order in `ChangeKind`, path). Output is deterministic.

Worked example, v1 → v2 (§5):
- `amount` → `amount_due`: jaccard 1.0 and the names contain each other, so the score is 0.6 + 0.3 = 0.9. That is a rename with confidence 0.9.
- `memo` (str) vs `currency` (str): no shared hashes and a name ratio below 0.5, so they stay `field_removed` + `field_added`.
- `number`: same path, str → int, so `type_changed`.

### 4.8 `usage.py`

**Spans** are absolute byte offsets into the file's bytes.
- Build them from AST `lineno`/`col_offset`/`end_*`; `col_offset` is a UTF-8 byte offset within its line.
- Add a table of line-start byte offsets built from the raw bytes, splitting on `\n` so CRLF files work.
- Never compute spans from `str` indices.

```python
@dataclass(frozen=True)
class Span: start: int; end: int

@dataclass(frozen=True)
class EndpointRef: api: str; endpoint_id: str; method: str; path: str

Access = Literal["subscript", "get", "none"]     # how the last key was read; "none" = use of a bound name
Context = Literal["concat_str", "arithmetic", "add_unknown", "format", "numeric_cast", "compare",
                  "iterate", "passed", "bool_test", "stored", "other"]

@dataclass(frozen=True)
class CallSite: file: Path; line: int; col: int; api: str; endpoint_id: str; method: str; span: Span; function: str | None

@dataclass(frozen=True)
class FieldRead:
    file: Path; line: int; col: int
    api: str; endpoint_id: str
    path: str | None             # None = unresolved
    access: Access
    context: Context
    key_span: Span | None        # string literal of the last key, quotes included: '"amount"'
    expr_span: Span              # the whole read expression: 'inv["number"]' (or the name, for access "none")
    function_span: Span | None   # enclosing def; None at module level
    reason: str | None = None    # when path is None: "dynamic_key" | "passed_out_of_module" | "unsupported_construct"
    lost_path: str | None = None # when path is None: the path of the value that was lost, if known (D62)

@dataclass(frozen=True)
class AuthSite: file: Path; line: int; api: str; call_span: Span
                kwarg: Literal["params", "headers"]; key: str; literal: bool

@dataclass(frozen=True)
class PaginationSite: file: Path; line: int; api: str; endpoint_id: str; loop_span: Span
                      request_param: str | None; response_field: str | None

@dataclass
class UsageIndex:
    call_sites: list[CallSite]; reads: list[FieldRead]; auth_sites: list[AuthSite]
    pagination_sites: list[PaginationSite]; warnings: list[str]
    file_hashes: dict[Path, str]           # sha256 hex of the exact bytes scanned
    def reads_for(self, api: str, endpoint_id: str) -> list[FieldRead]
    def used_endpoints(self) -> set[tuple[str, str]]

def endpoint_refs(cfg: DriftConfig) -> list[EndpointRef]
def scan(cfg: DriftConfig) -> UsageIndex   # every *.py under code.paths, minus exclude
def scan_source(source: bytes, file: Path, endpoints: list[EndpointRef],
                auth_keys: dict[str, set[str]], *, first_party_modules: set[str] = frozenset(),
                seeds: list[tuple[str, str, str, str]] = ()) -> UsageIndex
# auth_keys: api → names to look for (the configured name plus every alternative's name)
# seeds: (function_name, api, endpoint_id, path) binding a function's first parameter (webhook handlers)
```

The scanner works in rules A–I:

**A. Call sites.** A call matches an endpoint when:
- The callee is `<expr>.get/.head/.post/.put/.patch/.delete(url, …)`, with the method taken from the attribute name, or `<expr>.request("METHOD", url, …)`. This covers `requests.get`, `httpx.get`, `client.get`, `self.session.get`, and `await client.get(…)` (unwrap `Await`).
- The URL argument (first positional or `url=`) reduces to a **skeleton**:
  - str constants are kept
  - f-string literal parts are kept and each `{…}` becomes `{}`
  - `a + b` is joined
  - a module-level name bound to a str constant is substituted
  - anything else becomes `{}`
  - a `?…` query part is dropped
- The endpoint template, with each `{param}` replaced by `{}`, matches the **end** of the skeleton. A template `{}` matches exactly one non-empty segment without `/`, and a leading skeleton `{}` (the base URL) absorbs anything.
- The methods are equal.
- If several endpoints match, prefer the one with the most literal characters, so `/invoices/export` beats `/invoices/{id}`.
- `totals.get("x", 0)` and `os.environ.get("A")` never match, because their skeletons don't end with a template.

**B. Response values.**
- A matched call's result is a response.
- `resp.json()` yields a *tracked value* `(api, endpoint_id, "$")`.
- Other methods on a response (such as `raise_for_status()`) are ignored.

**C. Reads on a tracked value at path P.** Each step of a chain emits its own `FieldRead`, so `body["data"][0]["id"]` emits `$.data`, `$.data[]` and `$.data[].id`.
- `v["k"]` reads `child_key(P, "k")` with access subscript; `key_span` is the literal.
- `v.get("k")` and `v.get("k", d)` read the same path with access get.
- `v[<int constant>]` reads `child_item(P)` with access subscript and no key_span.
- Any other key expression produces an unresolved read with reason `dynamic_key`.
- `for x in v` and comprehensions bind `x` to `child_item(P)`.
- `v.items()`/`.values()`/`.keys()` produce an unresolved read with reason `unsupported_construct`.

**D. Bindings** are flow-insensitive per function scope. A name assigned several different tracked values gets reads for each.
- `a = <tracked>` binds, as do annotated assignments and the walrus operator.
- `lst.extend(<tracked P>)` and `lst += <tracked P>` bind `lst` to P.
- `lst.append(<tracked Q>)` makes `lst` a list whose elements are Q: iterating it or indexing it with an int yields Q.
- Every **use** of a bound name emits a `FieldRead` (access `none`, `expr_span` = the name, context from the use site), *unless* the use is immediately subscripted, `.get`-ed or used as a method receiver. In those cases the child read stands for it.
- Storing a tracked value into an attribute, a global or a dict produces an unresolved read with reason `unsupported_construct`. So does unpacking one (`a, b = v`).

**E. Interprocedural flow, same module only.** Iterate to a fixed point, at most 5 rounds.
- A module-level function whose `return` is tracked makes calls to it (`f(...)` by name) evaluate to that tracked value.
- Calling a module-level function with a tracked argument, positional or keyword, binds the matching parameter. `*args` and `**kwargs` are ignored.
- Passing a tracked value to any other callable emits a read with context `passed`.
- If that callable is imported from a **first-party** module (its name is in `first_party_modules`, derived from files under `code.paths`), additionally emit an unresolved read with reason `passed_out_of_module`. Stdlib and third-party calls such as `print`, `json.dumps` and `logger.info` do not do this.
- Classes and methods are not followed.

**F. Context of a read**, from the AST parent of its expression. The first matching row wins.

| Parent of the read expression | Context |
|---|---|
| The read is itself read deeper (subscript, `.get`, method call on it) | other |
| `BinOp(Add)` whose other operand is a str constant or an f-string | concat_str |
| `BinOp(Add)` with an int/float constant; `BinOp` with Sub/Mult/Div/FloorDiv/Mod/Pow; the same in `AugAssign` | arithmetic |
| Any other `BinOp(Add)` or `AugAssign(Add)` | add_unknown |
| `FormattedValue` in an f-string; `str(x)`; `"…" % x`; `"…".format(x)` | format |
| `int(x)`, `float(x)`, `Decimal(x)`, `round(x)` | numeric_cast |
| `Compare` | compare |
| A `for` or comprehension iterable; an `.extend(x)` argument; `lst += x` | iterate |
| `if x`, `while x`, `not x`, a `BoolOp` operand, a ternary test | bool_test |
| An argument to any other call | passed |
| An assignment value; a list/dict/tuple literal element; a subscript index (`d[x]`); a `return` value | stored |
| Anything else | other |

**G. Auth sites.** For every endpoint call site and every `httpx.Client(…)` / `httpx.AsyncClient(…)` constructor:
- A `params=` or `headers=` dict literal with a str-constant key in `auth_keys[api]` produces `AuthSite(literal=True)`. Header names compare case-insensitively.
- On an endpoint call site, a `params=`/`headers=` value that isn't a dict literal produces `AuthSite(key="", literal=False)`.
- A constructor site is assigned to every API whose `auth_keys` contain the key found.

**H. Pagination sites.** A `while` or `for` loop that contains an endpoint call site, where:
- the call's params dict literal has a key in {page, cursor, offset, page_token, starting_after}, or
- the loop body reads a top-level response field in {has_more, next_cursor, next_page_token, next, cursor, page, offset}.

`request_param` and `response_field` (a path such as `$.has_more`) record what was found.

**J. No silent loss (D61).** A value that the scanner starts to follow must end in a tracked read or an unresolved read, never in nothing. Besides rules A–E, the scanner therefore follows the value-preserving builtins and containers, and reports what it cannot follow:
- Followed: `list`/`tuple`/`set`/`sorted`/`reversed`/`iter`, `enumerate` and `zip` (also as tuple targets), `filter`, `min`/`max`/`next`, `.copy()`/`copy.deepcopy`, `dict(x)`/`{**x}`, `.pop`/`.setdefault`/`.update`, list/tuple/set literals and comprehensions, dict literals and comprehensions (`.values()`, `.items()`, `d[k]`), generators (`yield`), `json.loads(resp.text)`, and lambdas given to `key=`, `map`, `filter`, `reduce` and `.sort`, or module functions given the same way.
- Reported as unresolved (`unsupported_construct`): a value returned from a method, a nested function or an ambiguous name; a lambda that is used as a value; a list or dict nested inside another; `itertools`-style rearrangers (`chain`, `groupby`, `partial`, `getattr` ...); and a first-party or class callable given as a callback.

**I. Robustness.**
- Parse with `ast.parse(source_bytes)`.
- A file with a `SyntaxError` is skipped and gets a warning naming it; the other files are still scanned.
- The scan never executes code.

### 4.9 `classify.py`

```python
Severity = Literal["BREAKING", "RISKY", "SAFE"]

class UsageRef(BaseModel):
    file: str; line: int; col: int       # file: posix path relative to the config dir
    path: str | None; access: str; context: str

class FixPlan(BaseModel):
    strategy: Literal["auto", "assisted", "none"]
    fixer: Literal["rename_key", "type_coerce", "auth_move", "pagination", "llm"] | None = None
    description: str
    suggestion: str | None = None        # human-readable snippet (filled by fixers.attach_suggestions)

class Finding(BaseModel):
    id: str                              # == change.id
    change: Change
    severity: Severity
    usages: list[UsageRef]               # the reads/sites behind the decision, sorted by file and line
    fix: FixPlan
    source: Literal["probe", "runtime"] = "probe"

def classify(changes: list[Change], usage: UsageIndex, cfg: DriftConfig) -> list[Finding]
```

Terms used in the table:
- An **affected read** of a field change at P is a resolved read of that endpoint with `path == P` or `is_descendant(path, P)`.
- **Unresolved reads** are reads of that endpoint with `path is None`.
- An endpoint is **used** if it has a call site or any read (webhook handlers).
- An auth site **uses** a placement when `params` ↔ query or `headers` ↔ header, and its key equals the placement's name (case-insensitive for headers).
- A pagination site **uses** a style when its `request_param` or `response_field` equals that style's value.

Matrix: the first matching row wins.

| # | Change | Condition | Severity | Fix plan |
|---|---|---|---|---|
| 1 | any | endpoint not used | SAFE | none |
| 2 | field_added | | SAFE | none |
| 3 | field_removed, field_renamed, type_changed, became_nullable, presence_dropped | no affected reads | SAFE | none |
| 4 | field_renamed | confidence ≥ 0.7 and no `details.type_change` | BREAKING | auto · rename_key |
| 5 | field_renamed | otherwise | BREAKING | assisted · llm (suggest the rename) |
| 6 | field_removed | some affected read has access subscript | BREAKING | assisted · llm |
| 7 | field_removed | otherwise (only `.get` or name uses) | RISKY | assisted · llm |
| 8 | type_changed | the per-read rules below; severity = the worst read | per read | auto · type_coerce if every non-SAFE read is coercible, else assisted · llm |
| 9 | became_nullable | | RISKY | assisted · llm |
| 10 | presence_dropped | some affected read has access subscript | RISKY | assisted · llm |
| 11 | presence_dropped | otherwise | SAFE | none |
| 12 | status_changed | both statuses are 2xx | SAFE | none |
| 13 | status_changed | otherwise | BREAKING | none |
| 14 | auth_changed | some auth site of the API uses the new placement and none uses the old | SAFE | none |
| 15 | auth_changed | ≥ 1 auth site uses the old placement, and the API's endpoint call sites have no `literal=False` site | BREAKING | auto · auth_move |
| 16 | auth_changed | otherwise | BREAKING | assisted · llm |
| 17 | pagination_changed | some pagination site uses the new style and none uses the old | SAFE | none |
| 18 | pagination_changed | ≥ 1 pagination site | BREAKING | assisted · pagination (llm with `--llm`) |
| 19 | pagination_changed | no pagination site | RISKY | none |
| 20 | endpoint_unreachable | | RISKY | none |

**Escalation rule (S7).** For the five field-change kinds of row 3, if the endpoint has any unresolved read, a SAFE result becomes RISKY with plan `assisted · llm` and the description "usage of this response could not be fully traced". An unresolved read that knows what it lost (`lost_path`) only counts for a change at that path, above it or below it, because a lost value cannot hide reads elsewhere (D62); one without it counts for every change.

**Per-read rules for `type_changed`.** Let old and new be the non-null type sets, and let num = {int, float}.
- **Descendant read** (a read below P) and new has neither object nor array: BREAKING, not coercible.
- **Scalar → object/array**, for exact reads with context concat_str, arithmetic, add_unknown, format, numeric_cast or compare: BREAKING, not coercible. Any other context: RISKY.
- **Scalar → scalar**, by context:
  - `format`, `numeric_cast`: SAFE.
  - `concat_str`, or `add_unknown` with old ⊆ {str}, and new has a non-str type: BREAKING, coercible (wrap `str(…)`).
  - `arithmetic`, or `add_unknown` with old ⊆ num:
    - new contains str: BREAKING, coercible (wrap `int(…)` if old == {int}, else `float(…)`)
    - int → float: RISKY, not coercible
    - float → int: SAFE
  - `compare`, `bool_test`: RISKY, not coercible. The result can silently change.
  - `iterate`: BREAKING if new has neither str nor array, else RISKY; not coercible.
  - `passed`, `stored`, `other`: RISKY, not coercible.

**Sorting.** BREAKING, then RISKY, then SAFE; within each, by api, endpoint and path.

### 4.10 `report.py`

```python
def summarize(findings) -> dict[str, int]          # {"breaking": n, "risky": n, "safe": n}
def render_terminal(findings, console: rich.console.Console, *, report_path: Path | None = None) -> None
def write_markdown(findings, path: Path, *, generated_at: str, secrets: set[str]) -> None
def write_json(findings, path: Path, *, generated_at: str, secrets: set[str]) -> None
def redact(text: str, secrets: set[str]) -> str     # each secret of length ≥ 4 → "***"
```

- **Terminal:** rich tables grouped by endpoint. BREAKING is red, RISKY yellow, SAFE green. End with a summary line and the report path.
- **Markdown:** it must work as a PR body.
  - Title, `generated_at` and a summary line.
  - Sections `## Breaking`, `## Risky`, `## Safe`; omit empty ones.
  - Per finding: kind, path (→ new_path), old → new, usages as `file:line`, the fix plan, and the suggestion in a fenced block.
- **JSON:** `{"schema_version": 1, "generated_at", "summary", "findings": [Finding.model_dump(mode="json")]}`, sorted.
- Given the same `generated_at`, both files are byte-identical across runs.
- All text passes through `redact`.

### 4.11 `fixers/`

```python
# fixers/edit.py
@dataclass(frozen=True)
class Edit: file: Path; start: int; end: int; replacement: bytes
class EditError(Exception): ...
def file_sha256(data: bytes) -> str
def splice(source: bytes, edits: list[Edit]) -> bytes    # pure; one file; applied from the end backwards
def apply_edits(edits: list[Edit], expected_hashes: dict[Path, str], *, allowed_roots: list[Path]) -> dict[Path, tuple[bytes, bytes]]
def restore(backup: dict[Path, tuple[bytes, bytes]]) -> None   # writes the old bytes back
def unified_patch(backup: dict[Path, tuple[bytes, bytes]], root: Path) -> str  # difflib; a/ b/ paths relative to root

# each fixer module: rename_key.py, type_coerce.py, auth_move.py, pagination.py, llm.py
@dataclass
class FixResult: edits: list[Edit]; suggestion: str | None = None; skipped_reason: str | None = None
def plan(finding: Finding, usage: UsageIndex, cfg: DriftConfig) -> FixResult
```

**`splice`.** Two edits overlap if `s1 < e2 and s2 < e1`; two inserts at the same offset also count. Overlaps raise `EditError`.

**`apply_edits`** is all-or-nothing:
1. Every file must be under `allowed_roots` (the `code.paths`), and its current sha256 must equal the expected hash ("changed since scan").
2. Splice each file, then `ast.parse` the new bytes of every `.py` file.
3. Only if all checks pass, write every file (temp file + `os.replace`). On any failure, nothing is written.

**`rename_key`.** For each read of *this* endpoint with `path == change.path` and a `key_span`, replace the literal with the new last segment, keeping the quote character: `"amount"` → `"amount_due"`, `'amount'` → `'amount_due'`. If a literal isn't a plain string (prefixes, escapes, implicit concatenation), skip it with a reason.

**`type_coerce`.** Wrap the `expr_span` of each coercible read: `str(<expr>)`, `int(<expr>)` or `float(<expr>)` (§4.9). Reads with context format or numeric_cast get no edit, which also makes the fixer idempotent.

**`auth_move`.** For each literal `AuthSite` of the API:
1. Re-parse the file bytes and find the `Call` whose span equals `call_span`.
2. **Remove the old entry:**
   - Not the last entry: delete from its key to the next entry's key.
   - The last of several: delete from the end of the previous value (including the comma) to the end of this value.
   - The only entry: delete the whole `params=`/`headers=` keyword, including its separating comma.
3. **Add the new placement:**
   - Header with a scheme: `f"Bearer {<value source>}"`; without a scheme, the original value expression.
   - If an existing `headers=` dict literal exists, insert the entry first in it; otherwise append a `headers={…}` keyword after the last argument.
   - Query placement works the same way with `params=`.
   - A non-literal target dict: skip with a reason.
4. The edits must not overlap (combine them into one edit over the argument list if needed), and the result must parse.

**`pagination`.** No edits. `suggest(finding, usage, cfg) -> str` returns a short explanation plus a code sketch of the loop at the pagination site, using the old and new `request_param`/`response_field`.

**`llm`**: see Phase 9.

**Orchestration**, in `fixers/__init__.py`:

```python
@dataclass
class FixOutcome:
    applied: list[str]            # finding ids fixed and kept
    remaining: list[str]          # finding ids not fixed
    notes: dict[str, str]         # finding id → reason / suggestion pointer
    rolled_back: bool
    verify_returncode: int | None
    patch: str                    # unified diff of what was applied (or attempted)
def attach_suggestions(findings: list[Finding], usage: UsageIndex, cfg: DriftConfig) -> None
def run_fix(cfg, findings, usage, *, dry_run=False, verify=True, use_llm=False,
            llm_client_factory=None, runner=subprocess.run) -> FixOutcome
```

`run_fix` flow:
1. Plan edits for every BREAKING/RISKY finding with strategy `auto`. Findings the fixer skips go to `remaining` with the reason.
2. With `dry_run`, splice in memory, write `reports/fix.patch`, and return. No files are touched.
3. Otherwise call `apply_edits`, checked against `usage.file_hashes`, and keep the backups.
4. With `use_llm`, re-scan, re-classify, and run the `llm` fixer on assisted findings (Phase 9), checked against the new hashes.
5. Re-scan and re-classify. Every finding counted as fixed must now be SAFE or gone; otherwise roll back everything.
6. If `verify` and a test command are set, run it (`shell=True`, `cwd=config_dir`, timeout, output captured). On a non-zero exit, roll back everything and print the tail of the output.
7. Write `reports/fix.patch` and return the outcome.

**Hard rule:** spans come from a scan made in the same process, checked against the file hash. Spans are never read from a report or a file.

### 4.12 `watch.py`

```python
def instrument(client: httpx.Client, *, config: str | Path | DriftConfig, api: str | None = None,
               sample_rate: float = 1.0, events_path: Path | None = None) -> httpx.Client
def instrument_async(client: httpx.AsyncClient, **same) -> httpx.AsyncClient
def observe(payload, *, config, api: str, endpoint: str, events_path: Path | None = None) -> list[Change]
def read_events(path: Path) -> list[dict]
```

**Hook.** Appends a response hook to `client.event_hooks["response"]`; it is async for `AsyncClient`. The hook must call `response.read()` (or `await response.aread()`) before touching the body, as httpx requires inside event hooks. Callers can still use `response.json()` afterwards.

**Setup.** Config and baselines load once, in `instrument()`. If that fails, return the client un-instrumented and log a warning.

**Matching a response.**
- The API is the `api` argument, or else the one whose `base_url` host matches the request.
- The endpoint is matched by method plus URL path (minus the base_url path prefix) against the endpoint templates.
- If there is no match, no baseline, or the body isn't JSON, ignore the response. Process a response with probability `sample_rate`.

**Diff.** Infer the body's shape and diff it against the baseline. Field changes and status only; auth and pagination are judged by probes. Report only:
- `field_removed`, and only when the baseline presence is ≥ 0.99
- `field_renamed`
- `type_changed`
- `became_nullable`
- `status_changed`

`field_added` and `presence_dropped` are too noisy on single responses.

**Dedup.** fingerprint = `sha1(sorted change ids)[:12]`, kept in an in-memory set seeded from the existing events file.

**Event.** Append one JSON line per new fingerprint: `{"ts", "api", "endpoint_id", "method", "path_template", "status", "fingerprint", "changes": [Change dicts]}`. Never a body, query string, header or value.

**Fail-open.** The hook body is wrapped in `try/except Exception`, logs at debug level to `driftpilot.watch`, and never raises.

**`observe()`** runs the same pipeline for `kind: webhook` endpoints. It returns the changes, or `[]` on any failure, and never raises.

### 4.13 `cli.py`

Every command takes `--config/-c` (default `driftpilot.yaml`). Output goes through a rich Console. `ConfigError`, `ContractError` and `EditError` print a readable message and exit 2.

| Command | Flow | Exit codes |
|---|---|---|
| `snapshot [--api] [--endpoint] [--force]` | `probe_all` + `snapshot_webhook`, then save the baselines. Refuse to overwrite an existing baseline without `--force` (exit 2). Write `<state_dir>/.gitignore` (`observed/`, `reports/`, `usage.json`, `events.jsonl`) if missing. | 0 ok · 1 some endpoint had an error · 2 |
| `scan [--json]` | Print a per-endpoint table (call sites, reads, unresolved, auth sites, pagination sites). Write `usage.json` with file, line, path, access, context and reason, but no spans. `--json` also prints it. | 0 · 2 |
| `check [--fail-on breaking/risky/never] [--offline] [--events PATH]` | Probe and save the observed contracts (`--offline`: load the existing ones), then diff against the baselines, scan, classify, `attach_suggestions` (Phase 7+), and merge events (Phase 8+). Render to the terminal and write the md and json reports. Warn about endpoints that have no baseline. | 0 nothing at/above the threshold · 1 findings at/above it · 2 |
| `fix [--dry-run] [--llm] [--llm-only] [--no-verify]` | Requires an observed contract for every baseline (otherwise exit 2: "run driftpilot check first"). Then diff, scan fresh, classify, `run_fix`, and print the outcome and patch path. `--llm-only` skips the rule-based fixers and gives every finding to the model (implies `--llm`, D90). After a fix that kept something it writes `reports/last-fix.json` (D91). | 0 everything fixed and verified, or nothing to fix · 1 findings remain or rolled back · 2 |
| `accept [--api] [--endpoint]` | `ContractStore.accept`, printing the moved files. | 0 · 2 |
| `pr [--branch] [--base] [--push] [--dry-run]` | After `fix`: branch `driftpilot/<api>-<fingerprint>`, one commit of the changed `.py` files under `code.paths`, and `reports/pr-body.md`. `--push` pushes and opens a draft PR with `gh`. Never force-pushes, approves or merges (D91). | 0 · 2 |

## 5. Demo scenario: PayFlow

### 5.1 Provider: `demo/provider/app.py` (FastAPI)

- **App factory.** `create_app(version: str = "v1") -> FastAPI`, plus a module-level `app = create_app()`. The current version lives in `app.state.version`.
- **`GET /healthz`** returns `{"ok": true}`. No auth.
- **`GET /__admin/version`** returns `{"version": "v1"}`. **`POST /__admin/version`** with `{"version": "v1"|"v2"|"v3"}` returns 200 and the new version; anything else returns 422. No auth (demo only).
- **`GET /invoices` auth.** The key is the env var `PAYFLOW_API_KEY`, default `demo-key`.
  - v1 and v2: query `api_key` must equal the key. Otherwise 401 `{"error": "invalid api key"}`.
  - v3: requires the header `Authorization: Bearer <key>`. A request with only `?api_key=` gets 401 `{"error": "api_key query parameter is no longer supported; use the Authorization header"}`.
- **`GET /invoices` pagination:**
  - v1 and v2: `page` (default 1) and `limit` (default 2) return `{"data": [...], "page": n, "has_more": bool}`.
  - v3: `cursor` (opaque, `"c<start index>"`; absent means the start) and `limit` return `{"data": [...], "next_cursor": "c2" | null}`. v3 ignores `page`.

Data, in fixed order:

| id | number (v1: str · v2+: int) | customer_id | amount (v1) · amount_due (v2+) | status | memo (v1 only) |
|---|---|---|---|---|---|
| in_1 | "1001" | cus_A | 1200 | paid | "Annual plan" |
| in_2 | "1002" | cus_B | 2000 | open | "Seats x4" |
| in_3 | "1003" | cus_A | 800 | paid | "Overage" |
| in_4 | "1004" | cus_B | 300 | void | "Credit adjustment" |
| in_5 | "1005" | cus_A | 500 | open | "Add-on" |

- v2 and v3 add `"currency": "usd"` to every invoice and drop `memo`.
- With `limit=2`: v1/v2 serve pages 1–3 with `has_more` true, true, false. v3 serves cursors (none) → `c2` → `c4` → `null`.
- Expected consumer results: totals `{"cus_A": 2500, "cus_B": 2300}` and labels `["INV-1001", "INV-1002", "INV-1003", "INV-1004", "INV-1005"]`.

### 5.2 Consumer: `demo/consumer/`

Write `billing.py` **exactly** as below. The golden tests depend on these line numbers: line 1 is the docstring, line 18 the `client.get` call, line 31 the totals line, and line 36 the label line.

```python
"""Sample PayFlow consumer: syncs invoices and computes per-customer totals."""
import os

import httpx

API_KEY = os.environ.get("PAYFLOW_API_KEY", "demo-key")


def make_client() -> httpx.Client:
    base_url = os.environ.get("PAYFLOW_BASE_URL", "http://127.0.0.1:8765")
    return httpx.Client(base_url=base_url, timeout=10)


def fetch_invoices(client: httpx.Client) -> list[dict]:
    invoices = []
    page = 1
    while True:
        resp = client.get("/invoices", params={"api_key": API_KEY, "page": page, "limit": 2})
        resp.raise_for_status()
        body = resp.json()
        invoices.extend(body["data"])
        if not body["has_more"]:
            break
        page += 1
    return invoices


def totals_by_customer(invoices: list[dict]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for inv in invoices:
        totals[inv["customer_id"]] = totals.get(inv["customer_id"], 0) + inv["amount"]
    return totals


def invoice_labels(invoices: list[dict]) -> list[str]:
    return ["INV-" + inv["number"] for inv in invoices]


def main() -> None:
    with make_client() as client:
        invoices = fetch_invoices(client)
    print(totals_by_customer(invoices))
    print(invoice_labels(invoices))


if __name__ == "__main__":
    main()
```

`demo/consumer/test_billing.py` is the consumer's own test. It runs against the live server named by `PAYFLOW_BASE_URL`:

```python
from billing import fetch_invoices, invoice_labels, make_client, totals_by_customer


def test_totals_and_labels():
    with make_client() as client:
        invoices = fetch_invoices(client)
    assert totals_by_customer(invoices) == {"cus_A": 2500, "cus_B": 2300}
    assert invoice_labels(invoices) == ["INV-1001", "INV-1002", "INV-1003", "INV-1004", "INV-1005"]
```

`demo/consumer/pytest.ini` contains just `[pytest]`, which makes the consumer its own pytest rootdir.

**Golden usage of `billing.py`**, asserted in Phase 5. The scan must contain at least these reads:

| line | path | access | context |
|---|---|---|---|
| 21 | `$.data` | subscript | iterate |
| 22 | `$.has_more` | subscript | bool_test |
| 30 | `$.data` | none | iterate |
| 31 | `$.data[].customer_id` | subscript | stored |
| 31 | `$.data[].customer_id` | subscript | passed |
| 31 | `$.data[].amount` | subscript | add_unknown |
| 36 | `$.data` | none | iterate |
| 36 | `$.data[].number` | subscript | concat_str |

It must also find:
- a CallSite at line 18 (`list_invoices`, GET)
- an AuthSite at line 18 (`params`, `api_key`, `literal=True`)
- a PaginationSite with `request_param="page"` and `response_field="$.has_more"`
- **no** unresolved reads
- read paths only within {`$.data`, `$.data[]`, `$.has_more`, `$.data[].customer_id`, `$.data[].amount`, `$.data[].number`}

### 5.3 Demo config: `demo/driftpilot.yaml`

```yaml
version: 1
apis:
  payflow:
    base_url: ${PAYFLOW_BASE_URL:-http://127.0.0.1:8765}
    auth:
      value: ${PAYFLOW_API_KEY:-demo-key}
      placement: query
      name: api_key
    endpoints:
      - id: list_invoices
        method: GET
        path: /invoices
        params: {page: 1, limit: 2}
probe:
  max_pages: 3
  delay_s: 0
code:
  paths: [consumer]
  exclude: ["consumer/test_*.py"]
verify:
  test_command: "{python} -m pytest -q consumer"
```

### 5.4 Demo flow (`demo/run_demo.py` and `tests/test_e2e.py` follow the same stages)

**Setup.**
- Delete `demo/.work/`, then copy `demo/consumer/` → `demo/.work/consumer/` and `demo/driftpilot.yaml` → `demo/.work/driftpilot.yaml`.
- Start `sys.executable -m uvicorn demo.provider.app:app --host 127.0.0.1 --port <free port>` with cwd = repo root.
- Wait for `/healthz`, up to 15 s.
- Set `PAYFLOW_BASE_URL` and `PAYFLOW_API_KEY` in the environment of every child process.
- Run the CLI as `sys.executable -m driftpilot -c demo/.work/driftpilot.yaml …`.

**Stages.**

| Stage | Step | Expected |
|---|---|---|
| v1 | `snapshot` | exit 0 |
| v1 | consumer tests | pass |
| v2 | switch the provider to v2; consumer tests | fail |
| v2 | `check` | exit 1: rename `amount` and type `number` are BREAKING (auto); `memo` and `currency` are SAFE |
| v2 | `fix` | exit 0: `amount_due` and `str(inv["number"])` applied |
| v2 | consumer tests | pass |
| v2 | `check` | exit 0 |
| v2 | `accept` | exit 0 |
| v3 | switch the provider to v3; `check` | exit 1: auth_changed is BREAKING (auto), pagination_changed is BREAKING (assisted) |
| v3 | `fix` | exit 1: auth edit applied, consumer tests fail on pagination, **everything rolled back**; the report contains a pagination suggestion |
| v3 | `fix --llm` (optional, only with credentials) | Claude rewrites `fetch_invoices`, kept only if the consumer tests pass |

**Teardown.** Always stop the server, in `finally`.

**`run_demo.py` flags:** `--port`, `--keep` (keep `.work`), `--llm`, `--non-interactive` (no "press Enter" pauses; pauses happen only when stdin is a TTY anyway). It exits 0 when every stage behaved as expected.

## 6. Safety invariants (every phase keeps these green)

| ID | Invariant | Guarding tests |
|---|---|---|
| S1 | Auth secrets never appear in contracts, reports, usage.json, events, logs, exception text or LLM prompts | test_config::test_secret_not_in_repr, test_probe::test_probe_never_leaks_secret, test_report::test_no_secret_in_reports, test_watch::test_event_contains_no_values, test_llm::test_prompt_redacts_secrets, test_e2e::test_no_artifact_contains_secret |
| S2 | Only GET/HEAD are probed unless `allow_unsafe_methods` | test_probe::test_probe_skips_unsafe_methods |
| S3 | No payload values are persisted: shapes hold types, counts and hashes; Changes and events hold neither values nor hashes | test_shape::test_no_raw_values_serialized, test_diff::test_changes_contain_no_values, test_watch::test_event_contains_no_values |
| S4 | The watcher fails open: it never raises and never alters the response | test_watch::test_fail_open_* |
| S5 | Fixes are all-or-nothing, hash-checked, and limited to `code.paths`; a failure restores every file byte for byte | test_fixers::test_all_or_nothing_across_files, test_hash_mismatch_aborts, test_outside_code_paths_rejected, test_fix_rolls_back_when_tests_fail |
| S6 | Edits change only the target bytes; CRLF, non-ASCII text and comments survive | test_fixers::test_preserves_crlf_and_utf8 |
| S7 | Unknown is never SAFE: unresolved usage escalates to RISKY | test_classify::test_unresolved_usage_is_risky |
| S8 | The LLM is opt-in: no client is created without `--llm` | test_llm::test_no_llm_without_flag |
| S9 | Tests never use the internet (§2 rule 7) | review in every phase |

## 7. Phases

Each phase lists what to build, the tests to write first (file → test → what it asserts), and its gate. **Every gate also includes:** `python -m pytest -q` (the full suite, earlier phases included) and `ruff check .`.

Shared test fixtures in `tests/conftest.py` grow over the phases. The phase that builds each one is in brackets.
- `provider(version)` [Phase 2]: a `TestClient(create_app(version), base_url="http://payflow.test")`.
- `use_provider(version)` [Phase 2]: uses the test's `monkeypatch` to replace `driftpilot.probe.make_client`, so probes reach the provider.
  - It returns a `TestClient` on that provider app.
  - Every `make_client` call gets a fresh `TestClient` on the same app, because the prober closes its clients. A version switch made through the returned client is seen by later probes.
- `demo_workdir(tmp_path)` [Phase 2]: copies `demo/consumer` and `demo/driftpilot.yaml` into `tmp_path` and returns it.
- `contract_for(version)` [Phase 3]: probes that provider with the demo config.

Helpers that already exist:
- `clean_env` [Phase 0]: removes `PAYFLOW_BASE_URL` and `PAYFLOW_API_KEY` from the environment.
- `write_config(text)` [Phase 0]: writes a `driftpilot.yaml` (into `tmp_path` by default) and returns its path.
- `run_cli(*args)` [Phase 2]: invokes the CLI in-process and re-raises unexpected exceptions.
- The constants `REPO_ROOT`, `DEMO_DIR`, `PROVIDER_BASE_URL` (`"http://payflow.test"`) and `DEMO_CONFIG_YAML` (the §5.3 YAML).

---

### Phase 0: Scaffold & config

**Build:**
- `pyproject.toml` (§3).
- `.gitignore`: `.venv/`, `__pycache__/`, `*.egg-info/`, `.pytest_cache/`, `.ruff_cache/`, `dist/`, `build/`, `demo/.work/`.
- `src/driftpilot/__init__.py` (`__version__ = "0.1.0"`), `__main__.py`, `config.py` (complete, §4.3).
- `cli.py`: all five commands with their options from §4.13. Each prints `not implemented yet (phase N)` and exits 2.
- An empty `fixers/__init__.py`.
- `tests/conftest.py`.

**Tests: `tests/test_config.py`**
- `test_load_minimal_config`: the §5.3 YAML loads. Defaults: method GET, pagination auto, `probe.max_pages == 3`, `store_examples is True`, `llm.model == "claude-opus-5-5"`, and the four default auth alternatives.
- `test_env_interpolation`: `${PAYFLOW_API_KEY}` comes from a monkeypatched env; `${MISSING:-fallback}` gives `"fallback"`; interpolation works inside larger strings (`${HOST}/v1`).
- `test_missing_env_var_raises`: the `ConfigError` message contains the variable name.
- `test_invalid_value_reports_dotted_path`: `placement: body` raises a ConfigError whose message contains `apis.payflow.auth.placement`.
- `test_unknown_key_rejected`: a typo such as `endpoint:` instead of `endpoints:` raises ConfigError.
- `test_duplicate_endpoint_ids_rejected`, `test_http_endpoint_requires_path`, `test_webhook_requires_samples`.
- `test_paths_resolved_relative_to_config_dir`: loaded from a different cwd, `code.paths` and `state_dir` are absolute and under the config dir.
- `test_secret_not_in_repr` (S1): the secret is absent from `repr(cfg)`, `str(cfg)` and `cfg.model_dump_json()`, and present in `cfg.secret_values()`.
- `test_python_placeholder`: `resolved_test_command()` replaces `{python}` with `sys.executable`, double-quoted if it contains spaces.
- `test_cli_help_lists_commands`: CliRunner `--help` shows snapshot, scan, check, fix and accept; `subprocess.run([sys.executable, "-m", "driftpilot", "--help"])` exits 0.

**Gate:** `python -m pip install -e ".[dev,demo]"` succeeds and `python -m driftpilot --help` works.

---

### Phase 1: Shapes & contracts

**Build:** `shape.py` (§4.2, §4.4) and `contract.py` (§4.5).

**Tests: `tests/test_shape.py`**
- `test_scalar_types`: `{"a":1,"b":1.5,"c":"x","d":true,"e":null}` gives int, float, str, bool and null. `true` is bool, not int.
- `test_path_grammar`: produces `$.customer.id`, `$["x-rate"]`, `$["a.b"]`, `$[]` and `$.m[][]`.
- `test_path_helpers`: `child_key`, `child_item`, `parent_path`, `last_segment` and `is_descendant` agree on plain and quoted keys.
- `test_array_elements_merged`: 3 invoices give `$.data[].amount` → `{"int": 3}`, `$.data` `item_count == 3`, presence 1.0.
- `test_optional_field_presence`: a key in 1 of 4 elements has presence 0.25.
- `test_mixed_types_union`: one str and one int element give `{"int": 1, "str": 1}`.
- `test_empty_array`: `item_count == 0` and no `[]` child paths.
- `test_max_array_items`: 1000 elements with a max of 50 give `item_count == 50`.
- `test_merge_shapes`: counts sum, `samples == 2`, presence is recomputed correctly, and hashes are a sorted union of at most 8.
- `test_example_hash_normalization`: `"1001"` and `1001` hash the same, as do `2.0` and `2`; `True` hashes as `"true"`; None, dict and list give None; a hash is 12 hex characters.
- `test_no_raw_values_serialized` (S3): the serialized shape of `{"memo": "Annual plan", "amount": 1234567}` contains neither `Annual plan` nor `1234567`.
- `test_store_examples_false`: no hashes are stored.

**Tests: `tests/test_contract.py`**
- `test_roundtrip`: save then load gives an equal model.
- `test_deterministic_bytes`: saving twice gives identical bytes, with sorted keys, a trailing `\n`, and no `\r\n` (even on Windows).
- `test_layout_paths`: baseline and observed paths follow §4.5.
- `test_accept_moves_baseline_to_history`, with a fixed `now`: the history file holds the old baseline, the baseline equals the former observed contract, the observed file is gone, and the moved paths are returned.
- `test_accept_without_previous_baseline`.
- `test_unknown_schema_version_raises`: raises `ContractError`.
- `test_all_sorted`.

---

### Phase 2: Demo provider, prober, `snapshot`

**Build:**
- `demo/__init__.py`, `demo/provider/__init__.py`, `demo/provider/app.py` (§5.1).
- `demo/consumer/` (`billing.py`, `test_billing.py`, `pytest.ini`) exactly as §5.2, and `demo/driftpilot.yaml` exactly as §5.3. The snapshot tests run in `demo_workdir`, which copies them (D30).
- `probe.py` (§4.6), including `snapshot_webhook`.
- The `snapshot` command (§4.13).
- conftest fixtures `provider`, `use_provider` and `demo_workdir`.

**Tests: `tests/test_provider.py`** (TestClient)
- `test_v1_pages`: page 1 has 2 invoices with `amount`, `number` as a str, and `memo`, plus `has_more: true`. Page 3 has 1 invoice and `has_more: false`.
- `test_v2_fields`: `amount_due`, `number` as an int, `currency`, and no `memo`.
- `test_v3_auth_and_cursor`: query `api_key` gets a 401 with the exact message; the header gets a 200 with the cursor chain c2 → c4 → null.
- `test_admin_switch`: a POST of v2 is reflected by GET; an invalid version gets 422.
- `test_bad_key_401`.

**Tests: `tests/test_probe.py`** (provider via `client=`, or `httpx.MockTransport`; `sleep` stubbed)
- `test_probe_v1_contract`: status 200, `$.data[].amount` is int, pagination is `page`/`page`/`$.has_more`, auth is query `api_key`, `sample_count == 3`, `requests_made == 3`.
- `test_probe_respects_max_pages`: `max_pages=2` makes 2 requests.
- `test_probe_v3_detects_auth_move`: with config query `api_key`, the contract's auth is header `Authorization` with scheme `Bearer`; `auth_attempts[0] == "query:api_key → 401"`; at most 6 attempts.
- `test_probe_v3_detects_cursor_pagination`: style cursor, `request_param == "cursor"`, `response_field == "$.next_cursor"`, 3 requests.
- `test_probe_auth_failure`: a wrong key gives `error == "auth_failed"`, status 401, an empty shape, and no exception.
- `test_probe_connection_error`: a MockTransport raising `httpx.ConnectError` gives status None and `error == "connection_error"`; the secret is not in any text.
- `test_probe_non_json`: an HTML response gives `error == "non_json"`.
- `test_probe_skips_unsafe_methods` (S2): a POST endpoint sends no request; with `allow_unsafe_methods` it does.
- `test_probe_link_header_pagination`: a MockTransport with `Link: <…>; rel="next"` gives style link, and the link is followed.
- `test_probe_never_leaks_secret` (S1): with the secret `sk_test_SECRET123`, it is absent from the ProbeResult repr, the contract JSON, `auth_attempts` and `caplog.text`.
- `test_snapshot_cli_writes_baseline`: CliRunner in `demo_workdir` with `use_provider("v1")` exits 0, writes the baseline file and `.driftpilot/.gitignore`.
- `test_snapshot_refuses_overwrite`: a second run exits 2; with `--force` it exits 0.
- `test_snapshot_webhook_from_samples`: a webhook endpoint with 2 sample files gives a merged shape, `sample_count == 2`, auth none and pagination none.

---

### Phase 3: Diff engine

**Build:** `diff.py` (§4.7) and the conftest fixture `contract_for(version)`.

**Tests: `tests/test_diff.py`**
- `test_identical_contracts_no_changes`.
- `test_field_added_and_removed`.
- `test_type_changed`: `$.data[].number` goes from `["str"]` to `["int"]`.
- `test_became_nullable`.
- `test_presence_dropped`: presence 1.0 → 0.5.
- `test_collapse_removed_object`: removing a `customer` object with 3 children gives exactly 1 `field_removed`.
- `test_empty_array_is_not_removal`: a new sample with `"data": []` gives no changes under `$.data[]`.
- `test_rename_detected`: v1 → v2 gives `field_renamed` `$.data[].amount` → `$.data[].amount_due` with confidence ≥ 0.7.
- `test_unrelated_not_paired`: `memo` removed and `currency` added stay separate.
- `test_rename_low_confidence`: `customer_ref` → `customer_reference` (same type, no shared hashes, the only pair) gives a rename with 0.4 ≤ confidence < 0.7.
- `test_rename_with_type_change`: `count: "3"` → `total_count: 3` with shared hashes gives a rename with `details["type_change"]`.
- `test_v1_to_v2_exact`: exactly {renamed amount, type_changed number, removed memo, added currency}.
- `test_v2_to_v3_auth_and_pagination`: exactly {auth_changed, pagination_changed}. `details["folded"]` contains the `$.page` and `$.has_more` removals and the `$.next_cursor` addition.
- `test_endpoint_unreachable`: an observed contract with `error="auth_failed"` gives exactly one `endpoint_unreachable`.
- `test_status_changed`.
- `test_deterministic_order_and_ids`: two runs are identical, and ids are 12 hex characters, stable for equal input.
- `test_changes_contain_no_values` (S3): the JSON of all changes contains no example values or hashes from the shapes.

---

### Phase 4: Usage scanner, part A (call sites, reads, contexts, sites)

**Build:**
- `usage.py` rules A–D and F–I (§4.8), within a single scope (module or function). Interprocedural flow comes in Phase 5.
- `demo/consumer/` and `demo/driftpilot.yaml` were already written in Phase 2 (D30). Check that they still match §5.2 and §5.3 exactly; don't rewrite them.

**Tests: `tests/test_usage.py`** (snippets through `scan_source`, unless noted)
- `test_call_site_literal_url`: `client.get("/invoices")`.
- `test_call_site_url_variants`: `f"{BASE}/invoices"`, `BASE + "/invoices"`, a module-level `BASE = "https://x"` constant, `requests.get`, `httpx.get`, `client.request("GET", url)`, `await client.get(...)`.
- `test_path_template_param`: `f"/invoices/{inv_id}"` matches `/invoices/{id}`; `/invoices/export` matches its own literal endpoint when both are configured.
- `test_method_must_match`: `client.post("/invoices")` is not a GET call site.
- `test_non_matching_get_ignored`: `totals.get("x", 0)` and `os.environ.get("A")` are not call sites.
- `test_json_root_and_subscript`: `body = r.json(); body["data"]` reads `$.data` with access subscript; the chained `r.json()["data"]` also works.
- `test_get_access`: `.get("k")` and `.get("k", 0)` have access get, and `key_span` covers the literal.
- `test_loop_and_comprehension_elements`: `for inv in body["data"]: inv["amount"]` and `[i["number"] for i in body["data"]]` read `$.data[].amount` and `$.data[].number`.
- `test_index_access`: `body["data"][0]["id"]` reads `$.data`, `$.data[]` and `$.data[].id`.
- `test_alias_and_name_uses`: `n = inv["number"]; s = "INV-" + n` gives a binding read (stored, with key_span) plus a name-use read (access none, concat_str, `expr_span` covering `n`).
- `test_contexts`: one assertion per row of the §4.8 F table.
- `test_key_span_bytes_exact`: a CRLF source with `x = "café"; y = inv["amount"]` on one line gives `source[s.start:s.end] == b'"amount"'`. Also check a single-quoted key.
- `test_expr_span_bytes_exact`: `source[e.start:e.end] == b'inv["number"]'`.
- `test_dynamic_key_unresolved`: `inv[k]` gives path None with reason `dynamic_key`.
- `test_auth_site_params_literal`: `params={"api_key": KEY, "page": p}` gives `AuthSite(params, "api_key", literal=True)`; `headers={"authorization": …}` matches case-insensitively; a non-literal `params=p` on a call site gives `literal=False`.
- `test_auth_site_client_constructor`: `httpx.Client(base_url=…, params={"api_key": KEY})`.
- `test_pagination_site`: a while loop with a `page` param and a `has_more` read gives `PaginationSite(request_param="page", response_field="$.has_more")`.
- `test_syntax_error_file_warned`: `scan()` over a tmp dir with one broken file gives a warning naming it, and the other files are still scanned.
- `test_exclude_globs`: excluded files are not scanned.
- `test_file_hashes_recorded`: the sha256 of the scanned bytes is recorded.

**Tests: `tests/test_demo_consumer.py`.** Import `billing` by file path with `importlib.util.spec_from_file_location` and a unique module name, and pass the `provider` TestClient as the client.
- `test_consumer_v1_results`: totals `{"cus_A": 2500, "cus_B": 2300}` and labels INV-1001…INV-1005.
- `test_consumer_breaks_on_v2`: raises `KeyError`.
- `test_consumer_breaks_on_v3`: raises `httpx.HTTPStatusError` (401).

---

### Phase 5: Usage scanner, part B (interprocedural, same module)

**Build:** `usage.py` rule E (§4.8): return propagation, parameter binding, `extend`/`+=`/`append`, the fixed point, and first-party detection.

**Tests:** add to `tests/test_usage.py`
- `test_return_propagation`: `def fetch(c): return c.get("/invoices").json()["data"]`, then `items = fetch(c)` and `for i in items: i["amount"]`, reads `$.data[].amount`.
- `test_param_binding_positional_and_keyword`: both `total(items)` and `total(invs=items)` bind `invs`.
- `test_extend_and_iadd`: after `lst.extend(body["data"])` or `lst += body["data"]`, iterating `lst` yields `$.data[]`.
- `test_append`: `out.append(inv)` in a loop, then `for x in out: x["id"]`, reads `$.data[].id`.
- `test_recursion_terminates`: mutually recursive functions reach a fixed point in ≤ 5 rounds without hanging.
- `test_first_party_call_is_unresolved`: `from helpers import summarize; summarize(body)`, with `helpers.py` under `code.paths`, gives an unresolved read with reason `passed_out_of_module`. `print(body)`, `json.dumps(body)` and `logger.info(body)` give context passed and are **not** unresolved.
- `test_attribute_store_is_unresolved`: `self.data = r.json()` gives an unresolved read with reason `unsupported_construct`.
- `test_demo_consumer_golden`: `scan(load_config("demo/driftpilot.yaml"))` satisfies the §5.2 golden table and the rules listed after it.

---

### Phase 6: Classify, report, CLI `scan` / `check` / `accept`

**Build:**
- `classify.py` (§4.9) and `report.py` (§4.10).
- The `scan`, `check` and `accept` commands (§4.13), without `attach_suggestions` and `--events` for now.

**Tests: `tests/test_classify.py`**
- `test_matrix`: parametrized, one case per row 1–20 of §4.9, built from a hand-made `Change` and a synthetic `UsageIndex`. Asserts severity, strategy and fixer.
- `test_type_changed_per_read_rules`: parametrized over the per-read rule list.
- `test_unresolved_usage_is_risky` (S7): a SAFE field change becomes RISKY when the endpoint has an unresolved read.
- `test_unused_endpoint_all_safe`.
- `test_auth_already_migrated_is_safe`: an AuthSite in `headers` with `Authorization` and none in `params` gives SAFE.
- `test_pagination_already_migrated_is_safe`.
- `test_type_coerce_auto_only_if_all_reads_coercible`: a concat_str read plus a compare read gives BREAKING with `assisted`.
- `test_demo_v1_to_v2`, on the real pipeline (probe the provider, diff, scan the demo consumer, classify): the rename is BREAKING, auto `rename_key`, with usage `billing.py:31`; the type change is BREAKING, auto `type_coerce`, with usage `billing.py:36`; `memo` and `currency` are SAFE.
- `test_demo_v2_to_v3`: auth_changed is BREAKING, auto `auth_move`; pagination_changed is BREAKING, assisted `pagination`.
- `test_sorted_output`.

**Tests: `tests/test_report.py`**
- `test_markdown_sections`: the Breaking/Risky/Safe headings (empty ones omitted), summary counts, `billing.py:31`, and the fix descriptions.
- `test_json_structure`: the keys `schema_version`, `generated_at`, `summary` and `findings`; findings parse back into `Finding`.
- `test_deterministic_given_timestamp`: the same input gives identical bytes.
- `test_terminal_render`: `Console(record=True, width=120)` output contains the severities and the summary line.
- `test_no_secret_in_reports` (S1): usage or description text containing the secret is written as `***` in both md and json.

**Tests: `tests/test_cli.py`** (CliRunner, `demo_workdir`, `use_provider`)
- `test_check_clean_exit_0`: baseline v1 and provider v1 exit 0, and the reports are written.
- `test_check_breaking_exit_1`: provider v2 exits 1, and `drift-report.json` has 2 BREAKING and 2 SAFE.
- `test_fail_on_thresholds`: a RISKY-only run (wrong key, so endpoint_unreachable) exits 0 by default and 1 with `--fail-on risky`. `--fail-on never` exits 0 even with BREAKING findings.
- `test_check_config_error_exit_2`: broken YAML exits 2 with a readable message.
- `test_check_offline_uses_observed`: a client factory that raises if called is never called.
- `test_check_without_baseline_warns`.
- `test_scan_writes_usage_json`: exits 0; `usage.json` lists the billing.py reads, with no spans and no secret.
- `test_accept_promotes`: after `check` on v2, `accept` makes the baseline v2 with v1 in history, and the next `check` on v2 exits 0.

---

### Phase 7: Fixers & `fix`

**Build:**
- `fixers/edit.py`, `rename_key.py`, `type_coerce.py`, `auth_move.py`, `pagination.py` (§4.11).
- `fixers/__init__.py` (`attach_suggestions`, `run_fix`).
- The `fix` command; `check` now attaches suggestions.

**Tests: `tests/test_fixers.py`**

Edit engine:
- `test_splice_multiple_edits_any_order`.
- `test_overlapping_edits_rejected`, including two inserts at the same offset.
- `test_preserves_crlf_and_utf8` (S6): in a CRLF file with a non-ASCII comment, editing one token leaves every other byte identical.
- `test_invalid_python_rejected_file_untouched`.
- `test_hash_mismatch_aborts` (S5): a file modified after the scan raises `EditError`, and nothing is written.
- `test_all_or_nothing_across_files` (S5): if the second file fails to parse, the first file is untouched too.
- `test_outside_code_paths_rejected` (S5).
- `test_unified_patch_format`: `--- a/…` / `+++ b/…` with relative paths.

`rename_key`:
- `test_rename_subscript_and_get`: `inv["amount"]` → `inv["amount_due"]`; `inv.get('amount', 0)` → `inv.get('amount_due', 0)`.
- `test_rename_leaves_unrelated_keys`: a dict literal `{"amount": 1}`, another endpoint's `x["amount"]`, and a comment mentioning amount all stay unchanged.

`type_coerce`:
- `test_concat_wraps_str`: `"INV-" + inv["number"]` → `"INV-" + str(inv["number"])`.
- `test_arithmetic_wraps_int_or_float`: old int wraps `int(…)`, old float wraps `float(…)`.
- `test_format_context_untouched`.
- `test_idempotent`: planning again on the fixed source gives no edits.

`auth_move`:
- `test_query_to_header_entry_positions`: `api_key` as the first, middle, last and only entry. Each case has an exact expected output string, keeps the other keys in order, adds `headers={"Authorization": f"Bearer {API_KEY}"}`, and parses.
- `test_merge_into_existing_headers_literal`.
- `test_client_constructor_site`.
- `test_non_literal_params_skipped`: `skipped_reason` is set and there are no edits.
- `test_header_to_query`: the reverse direction.

`pagination`:
- `test_suggestion_mentions_new_param_and_field`: the text contains `cursor` and `next_cursor`, and there are no edits.

`run_fix` and the CLI (`demo_workdir`, baseline v1, observed v2 via `check`):
- `test_fix_v2_end_to_end`, with verify command `{python} -c "import sys; sys.exit(0)"`:
  - exits 0
  - `billing.py` contains `"amount_due"` and `str(inv["number"])`
  - importing the fixed file and running it against the v2 provider gives the expected totals and labels
  - a re-scan plus classify finds no BREAKING findings
  - `fix.patch` is written
- `test_fix_rolls_back_when_tests_fail` (S5): with a verify command that exits 1, every file is byte-identical to before, `outcome.rolled_back` is true, and the CLI exits 1.
- `test_fix_dry_run`: no file changes, the patch is written, exits 0.
- `test_fix_idempotent`: a second run makes no edits and exits 0.
- `test_fix_requires_observed`: exits 2 with "run driftpilot check first".
- `test_v3_partial_fix_rolls_back`: baseline v2, observed v3, verify exits 1. The auth edit is applied and then rolled back; the pagination finding is in `remaining` with a suggestion; the CLI exits 1.

---

### Phase 8: Runtime watcher & webhooks

**Build:**
- `watch.py` (§4.12).
- Webhook `handler` seeding in `scan()` (`seeds`).
- `check --events`: runtime events go through `classify` with `source="runtime"`, deduplicated by change id; the probe finding wins.

**Tests: `tests/test_watch.py`** (`httpx.MockTransport`; baselines in a tmp state dir)
- `test_records_drift_event`: with a v1 baseline and a v2 body, exactly one event line with `field_renamed` and `type_changed`; the caller's `r.json()` still returns the body.
- `test_no_event_when_matching`.
- `test_dedup_within_and_across_instances`: 50 drifting requests write 1 line; a new `instrument()` on the same events file still leaves 1 line after more requests.
- `test_unknown_endpoint_ignored`.
- `test_fail_open_bad_baseline` (S4): with a corrupt baseline JSON, the client is returned, requests work, and nothing raises.
- `test_fail_open_non_json_body` and `test_fail_open_unwritable_events_path` (S4). For the latter, `events_path` is a directory.
- `test_event_contains_no_values` (S1, S3): the query secret, invoice values and header values are all absent from the events file.
- `test_sample_rate_zero`: no events.
- `test_optional_field_absence_not_reported`: a field with baseline presence below 0.99 missing from a response gives no event.
- `test_async_client`: `instrument_async` on an `AsyncClient` (run with `asyncio.run`) records the event.
- `test_observe_webhook`: with a webhook baseline from samples, `observe()` on a drifted payload returns the changes and appends an event; `observe()` on garbage returns `[]` without raising.
- `test_webhook_handler_usage`: `handler: hooks.py:on_paid`, reading `payload["data"]["amount"]`, gives a FieldRead `$.data.amount` for the webhook endpoint.
- `test_check_merges_events`: `check --events` adds runtime findings (`source: runtime`), deduplicated against probe findings.

---

### Phase 9: Claude-assisted fixes (`fix --llm`)

**Build:** `fixers/llm.py`, the `use_llm` path of `run_fix`, and the `--llm` flag.

**Availability.**
- `anthropic` is imported lazily inside the factory. `anthropic.Anthropic()` resolves credentials from an `ant auth login` profile or `ANTHROPIC_API_KEY`.
- If the package or credentials are missing, assisted findings stay in `remaining` with the note `LLM unavailable: <reason>`. Never crash.

**Request.**
- One request per (file, enclosing function) group of assisted findings.
- The prompt holds:
  - the changes: kind, paths, old/new, and the auth/pagination dicts
  - the new contract's paths and types (no values)
  - the current source of the function (`function_span`)
  - instructions: return the complete replacement function with the same name and signature, the minimal change, and no new imports
- Everything passes through `report.redact` with the config secrets.

**Call.**
```python
client.beta.messages.parse(
    model=cfg.llm.model, max_tokens=cfg.llm.max_tokens,
    betas=["server-side-fallback-2026-07-01"], fallbacks="default",   # server-side refusal fallback
    messages=[{"role": "user", "content": prompt}],
    output_format=FixProposal)
# class FixProposal(BaseModel): function_name: str; new_source: str; explanation: str
```
- Check `response.stop_reason == "refusal"` before reading `response.parsed_output`. A refusal means no edit and a note.
- Do not send `temperature`, `top_p`, `top_k` or `thinking`.
- If the installed SDK rejects an argument, look it up in the SDK docs rather than guessing, and record the change in §9.

**Validation.**
- `function_name` must equal the original.
- `new_source` must parse and define exactly one top-level function with that name.
- Re-indent it to the original `def` column, then splice it over `function_span`.
- Then the normal pipeline runs: the re-scan must resolve the finding, the verify command must pass, and any failure rolls back everything, including the auto edits from the same run.

**Tests: `tests/test_llm.py`.** A fake client exposes `.beta.messages.parse(**kw)`, records `kw`, and returns `SimpleNamespace(stop_reason=..., parsed_output=FixProposal(...))`.
- `test_no_llm_without_flag` (S8): `run_fix(use_llm=False)` never calls the client factory, which raises if called.
- `test_unavailable_is_graceful`: a factory raising `ImportError` gives notes containing "LLM unavailable", CLI exit 1, and no traceback.
- `test_request_shape`:
  - model `claude-opus-5-5` by default, or the configured model
  - the fallback beta and `fallbacks="default"`
  - no sampling parameters
  - `output_format is FixProposal`
  - the prompt contains the function source and the change path
- `test_prompt_redacts_secrets` (S1): function source containing the secret literal gives a prompt with `***` and no secret.
- `test_valid_proposal_applied`: the v3 pagination finding on a `demo_workdir` copy, with a fake proposal implementing cursor pagination. `billing.py` is updated and parses, the verify stub passes, and the re-scan classifies pagination as SAFE (row 17), so the change is kept.
- `test_wrong_function_name_rejected`, `test_unparseable_rejected`, `test_extra_definitions_rejected`.
- `test_refusal_handled`: `stop_reason == "refusal"` gives no edit and a recorded note.
- `test_failing_verify_rolls_back_llm_and_auto_edits` (S5): all files are restored byte for byte.

---

### Phase 10: End-to-end demo, CI example, docs

**Build:**
- `demo/run_demo.py` (§5.4).
- `tests/test_e2e.py`.
- `examples/github-workflow.yml`: daily cron plus `workflow_dispatch`. It runs `driftpilot check --fail-on breaking`; on failure it runs `driftpilot fix`, creates a branch, and opens a PR with `gh pr create --body-file .driftpilot/reports/drift-report.md`. The sandbox key comes from `secrets`.
- A pass over README.md so every command, flag, config key and output matches reality, and an update to its Status banner.

**Tests: `tests/test_e2e.py`** (marker `e2e`)
- Fixture: start uvicorn on a free port (§5.4), wait for `/healthz`, terminate in the finalizer.
- Use the secret `e2e-secret-key-123` for both provider and consumer.
- Run the CLI as `sys.executable -m driftpilot` subprocesses in a tmp copy.

Tests:
- `test_full_flow_v1_v2_v3`: every row of the §5.4 table with its exit code. After the v3 `fix`, every consumer file is byte-identical to its post-v2-fix state, and the report contains the pagination suggestion.
- `test_demo_sources_untouched`: the hashes of `demo/consumer/*` are unchanged afterwards.
- `test_run_demo_script`: `python demo/run_demo.py --non-interactive` exits 0, with a 180 s timeout.
- `test_workflow_example_valid`: `yaml.safe_load` succeeds and the text contains `driftpilot check` and `gh pr create`.
- `test_no_artifact_contains_secret` (S1): no file under the tmp `.driftpilot/` contains the secret.

**Gate:** also run `python demo/run_demo.py --non-interactive` once by hand and paste its final summary.

## 8. Progress

Agents tick a phase only when its gate passes.

- [x] Phase 0: Scaffold & config
- [x] Phase 1: Shapes & contracts
- [x] Phase 2: Demo provider, prober, `snapshot`
- [x] Phase 3: Diff engine
- [x] Phase 4: Usage scanner A
- [x] Phase 5: Usage scanner B (interprocedural)
- [x] Phase 6: Classify, report, `scan`/`check`/`accept`
- [x] Phase 7: Fixers & `fix`
- [x] Phase 8: Runtime watcher & webhooks
- [x] Phase 9: Claude-assisted fixes
- [x] Phase 10: E2E demo, CI example, docs

### Current state (updated 2026-12-16)

**All eleven phases (0-10) are done and ticked.** Gate output at this point: `python -m pytest -q` gives 815 passed (754 at the end of phase 10, plus the agent-driven demo's 61 tests, D89-D93), `ruff check .` gives "All checks passed!", and `python demo/run_demo.py --non-interactive` exits 0 with "All 20 checks passed: every stage behaved as expected."

| Area | Where | Tests |
|---|---|---|
| Config, shapes, contracts | `config.py`, `shape.py`, `contract.py` | `test_config` 32, `test_shape` 18, `test_contract` 16 |
| Demo provider, prober, `snapshot` | `demo/provider/app.py`, `probe.py` | `test_provider` 9, `test_probe` 35, `test_demo_consumer` 3 |
| Diff engine | `diff.py` | `test_diff` 36 |
| Usage scanner (incl. no-silent-loss rule J, webhook handler seeds) | `usage.py` | `test_usage` 248 |
| Classify, reports, `scan`/`check`/`accept` | `classify.py`, `report.py`, `cli.py` | `test_classify` 94, `test_report` 13, `test_cli` 19 |
| Fixers and `fix` (incl. `--llm`) | `fixers/` (`edit`, `rename_key`, `type_coerce`, `auth_move`, `pagination`, `llm`) | `test_fixers` 95, `test_llm` 39 |
| Runtime watcher, webhooks, `check --events` | `watch.py` | `test_watch` 47 |
| Verification pass | all of the above | `test_coverage_gaps` 44 |
| End-to-end demo, CI example | `demo/run_demo.py`, `examples/github-workflow.yml` | `test_e2e` 6 (marker `e2e`) |

**What has been run for real, not only in tests.** The §5.4 demo flow (v1 snapshot, v2 `check`/`fix`/`accept`, v3 `check`, `fix`, `fix --llm`) was run against a live uvicorn server with the demo consumer's own pytest as the verify command, after each of phases 7, 8 and 9 (only the Claude reply was faked). The package installs from `pyproject.toml` into a clean venv and the whole suite passes against that installed wheel. The Claude call was run through the real `anthropic` SDK against a mock transport (see D77).

**What has not been done.**
- Python 3.10 has not been run: only 3.14 is installed on the dev machine. It was checked statically (`vermin` reports 3.10 as the minimum; every file parses with `feature_version=(3, 10)`). CI should run the suite on 3.10.
- No real Anthropic request has ever been made: no credentials were spent. Everything about `--llm` is verified against the SDK's request shape and a mock transport, not against the live API. `run_demo.py --llm` is the way to try it once credentials exist.
- `examples/github-workflow.yml` is valid YAML and has the required commands (a test checks that), but it has never run on GitHub Actions.

**Git.** One commit, `3918267`, covers phases 0–6. Everything after it (phases 7, 8 and 9, the review fixes of D56 and D73–D76, `tests/test_coverage_gaps.py`) is **uncommitted**, by the user's instruction ("commit later"). `.gitattributes` holds `* -text`, so git stores bytes as they are and never rewrites line endings (the demo files and the fixers are byte-exact).

**Decisions waiting for the user.** Every entry in §9 is pending review except D30 (accepted), D38 (decided: no `httpx2`) and D62 (accepted). The ones most worth a look: D47 (conservative unresolved reads), D55 (calls into classes and methods are unresolved), D61 and D62 (what the scanner follows, and `lost_path` narrowing the S7 rule), D73 (outages are not drift: a deviation from §4.12), D78 to D80 (how `--llm` is gated and what counts as fixed), D82 (two Phase 7 tests replaced in phase 9, against rule 4, as D65 had announced).

**Known gaps (accepted, listed in D61).** Two tracked JSON arrays added with `+`; values handed to other libraries that build a structure (`pandas.DataFrame(rows)`); anything dynamic (`eval`, most of `getattr`). Runtime-only findings (`check --events`) are advisory: `fix` works from probe contracts (D74).

**Conventions an agent needs (learned the hard way).**
- Run tools through `.venv/Scripts/python.exe -m ...` (Windows, Python 3.14). `--config/-c` works before and after a command (D56).
- Line endings are mixed on purpose, and every edit must keep each file's own: `cli.py`, `probe.py`, `tests/test_config.py` and `tests/test_probe.py` are CRLF; the rest are LF. Read and write them as bytes or with `newline=""`.
- Never commit unless the user asks (§2 rule 6). Never delete, skip or weaken an earlier test (§2 rule 4); if one must change, record it in §9 first.
- `usage.json`, reports, events and observed contracts live under `.driftpilot/` (gitignored by `snapshot`); no secret may appear in any of them (S1), which `tests/test_watch.py`, `test_llm.py` and `test_cli.py` check.

## 9. Decisions log

Changes made when this spec was written from the original plan (2026-12-16):

- **D1.** `demo/run_demo.py` replaces `run_demo.sh`. The dev machine is Windows, and a Python runner works everywhere.
- **D2.** `fix` always re-scans in-process and hash-checks files before splicing. Byte offsets are never persisted or read back from a report, because stale offsets corrupt files.
- **D3.** Unresolved usage is RISKY, never SAFE (S7).
- **D4.** The usage scanner records the *context* of each read (concat/format/arithmetic/compare…). Severity and the type fix depend on it: str→int is SAFE in an f-string but BREAKING in `"INV-" + n`.
- **D5.** Added explicit safety invariants (§6): GET/HEAD-only probing, secret redaction, hashed examples only, a fail-open watcher, and all-or-nothing fixes limited to `code.paths`.
- **D6.** Pagination-related field changes fold into `pagination_changed`, so one provider change gives one finding.
- **D7.** Defined CLI exit codes (0/1/2) and `--fail-on` for CI.
- **D8.** Added the test files the original plan lacked: test_config, test_contract, test_provider, test_probe, test_classify, test_report, test_cli, test_demo_consumer.
- **D9.** Webhooks are in scope (the problem statement names webhook failures): webhook endpoints are built from samples, plus `observe()` and handler seeding.
- **D10.** Interprocedural tracing is limited to the same module (returns and parameters). Cross-module calls into first-party code become unresolved, and therefore RISKY.
- **D11.** `TypeInfo` stores `type_counts` (summable) instead of a type set plus a count, so merging samples is exact.
- **D12.** `accept` archives the old baseline to `history/<UTC stamp>/`.
- **D13.** The LLM fixer is opt-in, uses structured output, defaults to `claude-opus-5-5` with server-side refusal fallbacks, and goes through the same verification gate.
- **D14.** Tests use in-process `TestClient`/`MockTransport`. Only e2e tests start a localhost server.
- **D15.** The usage scanner is split into two phases (4 and 5), since it is the riskiest module.
- **D16.** The demo has three provider versions. v2 is fully auto-fixable; v3 shows the honest boundary (auth is auto-fixable, but pagination is assisted, so the run rolls back without `--llm`).

Phase 0 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D17.** `load_config` makes webhook `samples` absolute (relative to the config dir), like `code.paths` and `state_dir`. `snapshot_webhook(api_name, ep, settings)` receives no config dir, so it needs absolute sample paths.
- **D18.** Stricter config validation, so mistakes fail loudly:
  - `samples` on an http endpoint is rejected.
  - `handler` is only allowed on webhooks and must match `file.py:function`.
  - Numeric bounds: `timeout_s > 0`, `max_array_items >= 1`, `delay_s >= 0`, `verify.timeout_s > 0`, `llm.max_tokens >= 1`.
  - `config_dir` in the YAML raises a ConfigError.
  - `method` is case-insensitive (uppercased before validation).
- **D19.** `${VAR:-default}` uses the default when VAR is unset *or empty*, following shell semantics. Substituted values are not re-scanned.
- **D20.** `DriftConfig.endpoint()` raises `ConfigError` for an unknown API or endpoint id, so the CLI exits 2 with a readable message.
- **D21 (S1).** ConfigError messages are built from pydantic's error locations and messages only, never input values, and are raised `from None`. Pydantic's own text would echo the input mapping, auth value included. Guarded by `test_config::test_config_error_never_echoes_secret`.
- **D22.** Tooling:
  - The package version is single-sourced: pyproject declares `dynamic = ["version"]`, and hatch reads it from `src/driftpilot/__init__.py` (still `0.1.0`).
  - ruff gets `src = ["src", "."]`, so import sorting classifies `driftpilot`, `demo` and `tests` consistently.
- **D23.** `tests/conftest.py` holds the §5.3 YAML as `DEMO_CONFIG_YAML`, plus the `clean_env` and `write_config` fixtures. (`demo/driftpilot.yaml` was planned for Phase 4; D30 moved it to Phase 2.)

Phase 1 implementation notes (2026-12-16). These are additions within the spec. Pending user review.

- **D24.** Field paths are canonical, and the helpers validate them:
  - `parent_path`, `last_segment` and `is_descendant` raise `ValueError` on a malformed or non-canonical path. For example, `$["abc"]` must be written `$.abc`, and `$.a[0]` is not a path.
  - Quoted keys use plain `json.dumps`, so a non-ASCII key appears as `\uXXXX` inside a path.
  - Because each key has exactly one spelling, `is_descendant` can compare a segment-aligned text prefix.
  - Everyone (usage, fixers) must build paths with `child_key`/`child_item`, as §4.2 already says.
- **D25.** `infer_shape`:
  - Walks the document iteratively, so deep documents cannot hit the recursion limit.
  - Raises `TypeError` on a non-JSON value and `ValueError` if `max_array_items < 0`.
  - Treats tuples as arrays, and turns non-str dict keys into strings with `str()`.
- **D26.** `TypeInfo`, `Shape`, `AuthObservation`, `PaginationInfo` and `Contract` forbid unknown keys, like the config models. A hand-edited contract with a typo fails to load instead of being silently ignored.
- **D27.** `ContractStore` safety:
  - `api` and `endpoint_id` must match `^[a-z][a-z0-9_]*$` (otherwise `ContractError`), so a name can never escape the state dir.
  - `load`/`all` check that a file's location matches the api/endpoint_id inside it.
  - Unreadable, invalid or misplaced files raise `ContractError`.
  - `all` ignores files whose names don't fit the pattern.
  - Writes are atomic (temp file + `os.replace`).
- **D28.** `accept`:
  - Before moving anything, it loads every matching observed contract and refuses to overwrite an existing history entry (two accepts in the same second). So a failure moves nothing.
  - It returns the destination paths in the order moved: `[history, baseline]` per endpoint, or just `[baseline]` when there was no previous baseline.
  - A naive `now` is taken as UTC.
- **D29.** Public additions:
  - `contract.utc_timestamp(now=None)`, which formats `observed_at`.
  - `contract.contract_bytes(contract)`, the exact stored bytes.
  - The constants `shape.ROOT`, `shape.ITEM`, `shape.MAX_EXAMPLE_HASHES` and `contract.SCHEMA_VERSION`.

Phase 2 implementation notes (2026-12-16). D30 is accepted. The others are pending user review.

- **D30. Spec ordering (accepted by the user, 2026-12-16).**
  - *The conflict.* Phase 2's `test_snapshot_cli_writes_baseline` and `test_snapshot_refuses_overwrite` run "in `demo_workdir`". But §7 listed that fixture under Phase 6, and the files it copies (`demo/consumer/`, `demo/driftpilot.yaml`) under Phase 4.
  - *What Phase 2 did.* It built `demo_workdir` and wrote those files verbatim from §5.2/§5.3, so the tests stay exactly as written. `test_provider::test_demo_config_file_matches_spec` keeps the YAML byte-identical to §5.3, and Phase 2 also checked `billing.py` and `test_billing.py` byte for byte.
  - *Spec change made.*
    - §7 now builds `demo_workdir` and the demo consumer and config in Phase 2.
    - Phase 4 only checks the demo files against §5.2/§5.3, and Phase 6 no longer lists `demo_workdir`.
    - The §7 fixture list now names the phase that builds each fixture.
    - plan.md's phase table is updated to match.
- **D31. Auth negotiation.**
  - Any 401/403 that ends the negotiation is `auth_failed`, including when no secret is configured, where there is nothing else to try.
  - An alternative that fails with some other status doesn't stop the search.
  - A transport error ends the probe as `connection_error`; the attempt is listed as `→ connection_error`.
  - Deciding whether an alternative "differs": header names compare case-insensitively, and a scheme is ignored for query placements. Duplicate alternatives are tried once.
  - With no secret configured, `auth_attempts` is empty.
- **D32. Pagination details the spec leaves open.**
  - A later page that fails (transport error, non-2xx, non-JSON) stops pagination with a warning. The pages fetched so far are kept, and the contract has no error.
  - Cursor: an empty string also ends pagination.
  - Page: the first page number is the body's `page`, else `ep.params["page"]`, else 1.
  - Offset: pagination stops when the first list is empty or the next offset reaches `total`.
  - It also stops if the next request would repeat the previous one.
  - A `Link` URL is resolved against the response URL. A link to another origin is not followed, so the secret never goes to another host. Redirects are never followed either.
  - The URL's own query string (from a `Link` URL or a configured path like `/search?type=open`) is merged with the probe's params, which win on conflicts. httpx 0.29's `params=` *replaces* a URL's query; `test_probe_link_header_pagination` caught this.
- **D33. No-body responses.** HEAD requests and 204/205 responses record the status only: an empty shape, `sample_count` 1, and no error. Failed contracts have `sample_count` 0.
- **D34. `snapshot_webhook`.**
  - `status=200`, because `None` would mean "unreachable" to the diff (§4.7 rule 1).
  - `path=None`, and the method as configured.
  - A missing or invalid sample file raises `ConfigError`.
  - The `snapshot` command builds webhook contracts before probing, so sample errors fail fast.
- **D35. `snapshot` command.**
  - An endpoint whose probe fails is reported (exit 1) and gets **no baseline**: an error baseline would hide real drift later.
  - The existing-baseline check (exit 2 without `--force`) runs before any request.
  - Output is one line per endpoint, never wrapped; a table truncated its headers on 80-column pipes.
  - A note appears when the configured auth was rejected but an alternative worked.
  - `<state_dir>/.gitignore` gets a comment line plus the four entries.
- **D36. Secrets and logging.**
  - While probing, a logging filter on the `httpx`/`httpcore` loggers redacts the secret, raw and URL-encoded, from every record. httpx logs each request URL at INFO, query string included. Exception text is redacted too.
  - Failures that the contract records log at INFO. WARNING is kept for what only the log can tell, such as why a connection failed or why pagination stopped early.
  - The CLI prints DriftPilot warnings as `warning: …` lines.
  - On output streams that aren't UTF-8 (e.g. a Windows pipe), the CLI writes with `errors="replace"` and shows `→` as `->`, so output never crashes.
- **D37. Additions.**
  - `probe.select_endpoints(cfg, only_api, only_endpoint)` and `probe.skip_reason(ep, settings)`, which the CLI shares.
  - An optional `sleep=` parameter on `probe_all`.
  - The constants `SAFE_METHODS` and `MAX_AUTH_ATTEMPTS`.
  - Missing `path_params` raise `ConfigError` before any request.
  - Provider details the spec doesn't fix: it reads `PAYFLOW_API_KEY` on each request; a bad `page`/`limit` gets 422 and a bad cursor 400; its docs routes are off.
- **D38. Warning filter.** *(Decided by the user, 2026-12-16: leave as is; `httpx2` is not added, since it would be a new dependency under rule 9.)* pytest ignores Starlette 1.10's deprecation of `httpx` in `TestClient` ("install `httpx2`"). `httpx2` was not installed, because it would be a new dependency (§2 rule 9). This is an open question for the user.
- **D39. Test fixtures and ignore rules.**
  - `provider` and `use_provider`: each `make_client` call returns a fresh `TestClient` on one shared app, because `probe_all` closes its clients.
  - `run_cli` re-raises unexpected exceptions, so an exit-code check can't pass on a crash.
  - `.gitignore` gains `demo/.driftpilot/`, because the README shows snapshotting the demo by hand.

Phase 3 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D40. `Change` payloads the spec leaves open.**
  - `field_removed` has `old` = its sorted types (all of them, `null` included) and `new = None`; `field_added` is the mirror. `field_renamed` and `became_nullable` also carry full sorted type lists. Only `type_changed` drops `"null"`, as specified.
  - `presence_dropped` carries the presences rounded to 4 places.
  - Like the other models, `Change` forbids unknown keys.
  - `diff_contracts` raises `ValueError` if the two contracts are for different endpoints.
- **D41. Collapse and "no information".** One rule covers both: a removed (added) path is reported only if its parent exists in the *new* (old) shape as the right container, an object for a key child, an array with `item_count > 0` for an element child. A path under a missing parent is covered by the parent's change. A path under an empty array, or under a parent whose container type changed, is skipped.
- **D42. Folding detail.** A change is folded when its `path` *or* `new_path` equals a pagination field. Each `details["folded"]` entry is `{"id", "kind", "path", "new_path"}`, sorted like the main list. Folding runs after rename pairing, as §4.7 orders it. So a pagination key can pair with an unrelated key if their score is high enough; no such case occurs in the demo.
- **D43. Rename details.**
  - A pair is compatible when the non-null type sets are equal, even if both are empty, or when a hash is shared.
  - Array elements (`[]`) are never paired.
  - Ties between equal scores break on (old path, new path).
  - `diff.RENAME_MIN_CONFIDENCE` (0.4) and `diff.AUTO_FIX_CONFIDENCE` (0.7) are public constants for classify.
- **D44. Fixture.** `contract_for(version)` probes a fresh in-process provider with `demo/driftpilot.yaml`, with the demo env vars cleared (it uses `clean_env`).

Phase 4 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D45. What Phase 4 left for later.** Phase 4 built rules A–D (minus `extend`/`+=`/`append` bindings) and F–I, within one scope. `scan_source` accepted `first_party_modules` and `seeds` so its signature is final; Phase 5 uses the first, and `seeds` still waits for webhook handler seeding (Phase 8). Names in the enclosing scopes are visible to a function (closures and module globals); a name assigned in a function is local to it. Class-body names are not visible from methods.
- **D46. Context table, two readings.**
  - `"…" % x` is `format`. Read literally, the arithmetic row (which lists Mod) would match first and make the format row unreachable. So a `%` whose left operand is a str or f-string literal is `format`, including `"%s-%s" % (a, b)`. Any other `%` is `arithmetic`.
  - The "BoolOp operand" and "`if x`" rows also cover a comprehension's `if` clauses (`bool_test`).
  - `lst += x` is `iterate` when `lst` is a name assigned a list literal, list comprehension or `list(...)` in its scope, and `add_unknown` otherwise (D53). §4.8 F lists it under both rows, and its own table order puts `AugAssign(Add)` first.
- **D47. Conservative additions (S7).**
  - Storing a *response* (not only its JSON) into an attribute, dict, global or unpacking target is an unresolved read (`unsupported_construct`), because later reads through it are invisible.
  - A call-site `params=`/`headers=` dict literal that contains `**unpacked` entries also records a `literal=False` auth site, since its keys are unknown. That stops `auth_move` from guessing.
  - `resp.raise_for_status()` evaluates to the same response, so `resp.raise_for_status().json()` is traced.
- **D48. Positions and spans.**
  - `line` is the AST's 1-based line. `col` is the AST's 0-based UTF-8 byte offset.
  - `AuthSite.line` is the call's first line.
  - `PaginationSite.line` is the loop's first line.
  - Line starts are found with `\r\n|\r|\n` (Python's own rule; identical to splitting on `\n` for LF and CRLF files). A UTF-8 BOM shifts the first line by 3 bytes.
  - A file whose encoding is not UTF-8 is skipped with a warning, because AST columns would no longer be byte offsets of the file.
- **D49. File discovery.**
  - `scan()` skips `__pycache__`, `.git`, `.hg`, `.venv`, `venv`, `node_modules`, `.tox` and virtualenv directories (a `pyvenv.cfg`), so `code.paths: ["."]` can't make fixes edit site-packages.
  - It does not follow directory links.
  - `code.exclude` uses `fnmatch` on the path relative to the config dir (`*` crosses `/`).
  - A missing code path gives a warning.
  - A file that can't be parsed, read, or is too deeply nested is skipped with a warning and gets no `file_hashes` entry.
  - `file_hashes` keys are resolved absolute paths.
- **D50. Pagination sites.** One site per call: the innermost enclosing loop that has evidence (a pagination parameter in the call's `params` dict literal, or a read of a top-level pagination field of the same endpoint inside the loop, a `while` test included). A call that is the `for` loop's own iterable is not "in" the loop.
- **D51. Silent loss: resolved by D61 and D62.** (Opened in Phase 4: values passed through `enumerate`, `zip`, `sorted(...)` and similar lost their tracking without any warning, so a finding could look SAFE.)

Phase 5 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D52. Rule E, the flow.**
  - A call by name is followed only if it reaches a *top-level* function of the same module that is defined once and never rebound (no other def, assignment or import of that name at module level) and is not shadowed by a local. Its returns (tracked values, lists and responses alike) become the value of the call, and each call argument binds the matching parameter: positional (`posonlyargs` + `args`) or keyword (`args` + keyword-only).
  - An argument that binds no named parameter (`*args`, `**kwargs`, a surplus positional, an unknown keyword, a starred argument) is an unresolved read (`unsupported_construct`), because the value is lost. The spec only says that `*args`/`**kwargs` are ignored.
  - Flow runs in at most 5 rounds (every scope is solved, then arguments are bound); a final solve follows if the fifth round still changed something. The `_MAX_ROUNDS` limit of 10 passes inside one scope and a path-length cap stop `x = x["a"]` loops from growing forever.
- **D53. `extend` / `+=` / `append`.**
  - `lst.extend(x)` and `lst += x` bind `lst` to the tracked value or list of `x` (never a bare response). `+=` binds *any* name target, so `total += inv["amount"]` makes `total` carry `$.data[].amount`: a safe over-approximation that gives more reads, not fewer.
  - `lst.append(x)` makes `lst` a *list kind* whose elements are `x`. Iterating it or taking `out[0]` yields `x`'s path; `out[0]` itself records a read at that path (no key span).
  - Using a list-kind name records no read, because it has no field path; passing it out of reach is still unresolved.
  - The binding goes to the scope that owns the name, so an `ITEMS.extend(...)` inside a function reaches module-level readers.
- **D54. First-party calls.**
  - A call is out of module when the root name of its callee (`f`, `h.run`, `pkg.sub.go`) was imported from a first-party module and is not shadowed by a local. `import a.b` binds `a`, and `from . import x` / `from .m import y` are always first-party.
  - First-party module names are the file stems and directory names (relative to each `code.paths` root) of *every* `.py` file there, excluded files included.
  - Every response, tracked value or list among the call's arguments becomes an unresolved read (`passed_out_of_module`) on the argument expression, besides the ordinary `passed` read.
  - Standard-library and third-party callables stay plain `passed` reads.
- **D55. Classes and methods.** Phase 5 spec says classes and methods are not followed. Because README promises that such flows are RISKY, a call to a class defined in this module (`Report(body)`) or to a method of the enclosing class (`self.render(body)`, `cls.make(body)`) gives an unresolved read with reason `unsupported_construct`.

Health check before Phase 6 (2026-12-16). One defect found and fixed; pending user review.

- **D56. `--config/-c` before or after the command.** §5.4 runs `python -m driftpilot -c demo/.work/driftpilot.yaml <command>`, while §4.13 says each command takes `--config/-c`. Only the second form worked, so the demo and e2e invocations of §5.4 failed with "No such option: -c" (found by running the CLI against a live uvicorn server). The app now has a global `--config/-c` and every command keeps its own; a value given after the command wins, then the one before it, then `./driftpilot.yaml`. Tests: `test_config::test_config_option_works_before_and_after_the_command` and `test_command_level_config_wins_over_the_global_one`.

Phase 6 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D57. Classification details the table leaves open.**
  - Row 1 applies to every kind, so a change on an endpoint with no call site and no read is SAFE whatever it is.
  - The S7 escalation applies to *any* SAFE result of the five field kinds: no affected reads (row 3), a presence drop tolerated by every read (row 11), and a type change whose reads are all SAFE. The escalated finding lists the unresolved reads as its usages and has the exact description "usage of this response could not be fully traced".
  - Rules for `type_changed` that the spec does not cover give RISKY, never SAFE: a container whose children changed into another container type, a scalar rule with a combination it doesn't list (such as bool → int in arithmetic, or int → str in a concatenation), and an object that became a scalar.
  - Auth rows look at the auth sites of the API; pagination rows at the pagination sites of the endpoint. Row 18 needs only that some site exists.
  - Usage refs for sites carry `path=None`, `col=0`, and `access`/`context` of `params`|`headers` / `auth_site` and `loop` / `pagination_site`. Status and unreachable findings have none.
  - Findings sort by severity, api, endpoint, path, new path, kind, id (`classify.sort_findings`); `classify.relative_path` gives the posix path shown everywhere.
  - Descriptions use ASCII `->`. They are for people and may change; tests check the S7 one exactly.
- **D58. Reports.**
  - `report.write_usage_json`/`usage_document` (an addition) write `usage.json`: files relative to the config dir, no spans, secrets redacted.
  - JSON redaction works on the data (values and keys) before serializing, so a secret that needs JSON escaping is still caught. Markdown is redacted as a whole.
  - The terminal shows one four-column table per endpoint (Severity, Change, Fix, Used at). It writes `->` instead of `→` when the console's encoding is not UTF-8. The Markdown and JSON files always use UTF-8, `\n` and sorted keys.
  - Public helpers: `summary_line`, `change_values`.
- **D59. Commands.**
  - `check` rebuilds webhook contracts from their samples as the observed side, probes the rest, and saves every observed contract, failed probes included, so that a failure shows up as `endpoint_unreachable`. `--offline` with nothing observed is a usage error (exit 2).
  - A baseline with no observed contract and an observed contract with no baseline each give a warning; neither fails the run.
  - `--events` is accepted but exits 2 with "not implemented yet (phase 8)". `attach_suggestions` joins in Phase 7.
  - `accept` refuses (exit 2, nothing moved) to promote an observed contract whose probe failed, and exits 0 with a note when nothing is observed. Unknown `--api`/`--endpoint` names exit 2.
  - `scan --json` prints only the JSON document on stdout; its table goes to stderr.
- **D60. Placeholder tests were left out** on purpose: a test that asserts "`fix` is not implemented" or "`--events` exits 2" would have to be deleted when Phase 7 or 8 lands, which rule 4 forbids.

Silent-loss fix (2026-12-16). Requested by the user after D51; spec text in §4.8 (rule J, `lost_path`) and §4.9 (escalation) updated. D62 accepted by the user (2026-12-16); D61 pending review.

- **D61. What was wrong, and what is followed now.**
  - *Measured first.* 46 common flows were run through the scanner: 3 were tracked, 1 was reported, and **42 were lost silently**. That included `enumerate`/`zip`/`sorted`/`list`/`reversed`, `.copy()`, a list comprehension that is looped over later, lambdas in `key=`, dict building, `json.loads(resp.text)`, generators, and anything returned from a method (an API-client wrapper class). After the fix: 41 tracked, 5 reported, 0 lost.
  - *Value kinds.* Besides `resp` and `tracked` the scanner now keeps `list` (elements are tracked at a path), `map` (values are), `pairs` (what `enumerate`/`zip`/`.items()` give) and `raw` (a response body as text). The dict keys a user writes in a literal are not response keys: reads through a `map` or `list` never carry a `key_span`, so no fixer can edit them.
  - *Tuple targets.* `for i, x in enumerate(xs)`, `zip(a, b)` and `d.items()` bind each name to its own source; the counter `i` stays untracked. Other unpacking of a tracked JSON value is still unresolved, as the spec says.
  - *Callbacks.* Lambda parameters are bound to the elements they are applied to (`sorted`/`min`/`max(..., key=)`, `map`, `filter`, `reduce`, `takewhile`/`dropwhile`, `.sort(key=)`); a module function used the same way gets its parameters bound like a call. Lambda parameters count as locals of the enclosing function.
  - *Reported, not followed* (`unsupported_construct`): see §4.8 J. A method or nested function that returns a response value is reported even when the value is a scalar field, because without the contract the scanner cannot tell a scalar from a container.
  - *Known gaps that remain.* Two tracked JSON arrays added with `+` (indistinguishable from adding two numbers). Values given to standard-library or third-party code that builds a structure (`pandas.DataFrame(rows)`, `attrs`/`pydantic` classes from other packages) are only a `passed` read, as in spec rule E. Dict-like objects other than literals and comprehensions. Dynamic code (`getattr`, `eval`) is reported only for the names in `_REARRANGERS`.
- **D62. `lost_path`: say what was lost.** *(Accepted by the user, 2026-12-16.)*
  - Every unresolved read now records, when known, the path of the value that was lost (`FieldRead.lost_path`, an optional field with a default, also in `usage.json`). A lost value at Q can only hide reads at or below Q.
  - The S7 escalation therefore applies to a change at Q, above Q or below Q, and to every change when `lost_path` is None. Without this, ordinary code that builds output records from fields (`out.append({"id": inv["id"], "tags": [...]})`) would turn every finding on its endpoint RISKY.
  - This narrows the spec's "any unresolved read". It is still sound for what the scanner knows, and unresolved reads without a path keep the old behavior.
  - The de-duplication of reads now includes `lost_path`; otherwise two values lost by one expression would collapse into the first.

Phase 7 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D63. Edit engine.**
  - `FixResult` lives in `fixers.edit` (so the fixer modules can import it without a cycle) and is re-exported by `driftpilot.fixers`. Added: `check_overlaps`, `preview_edits` (every check of `apply_edits`, no writes; used by `--dry-run`) and `read_scanned` (a file's bytes, only if they still match the scan).
  - Every edited file must have a recorded hash ("was not scanned" otherwise), lie under a `code.paths` root (compared by resolved path, so `consumer_evil/` is not under `consumer/`), and, when it is a `.py` file, still parse.
  - Writes go through a temp file in the same directory and keep the file's permission bits. If a write fails half way, the files already replaced are put back and `EditError` is raised.
  - Edits that touch the same bytes are rejected, including two insertions at one offset and an insertion inside a replaced range. An insertion at the start or end of a replaced range is fine.
  - `unified_patch` keeps each line's own ending, so a CRLF file shows CRLF lines in its patch.
- **D64. The fixers.**
  - `rename_key` edits only the key literal of reads at exactly the renamed path. It skips the whole finding (reason given, nothing edited) if any literal is not a plain `"key"`/`'key'` (prefix, escape, implicit concatenation), no longer holds the old key, is shared with a read of another endpoint, or the new key would need escaping. A rename read only through a variable has no literal to edit and is skipped.
  - `type_coerce` inserts `str(`/`int(`/`float(` before and `)` after each read that needs it (insertions only, so the read itself is never rewritten), using `classify.type_rule`, which now returns the cast to use (replacing the private `_type_rule`). If any non-SAFE read cannot be fixed by a cast, nothing is edited.
  - `auth_move` handles each literal call separately: remove the old entry (first, middle, last or only entry; the whole keyword if it was the only entry), then put the new entry first in an existing `headers=`/`params=` literal (on its own line if that dict is multi-line) or append a new keyword after the last argument. A header value is `f"<scheme> {NAME}"` when the credential is a plain name or attribute chain, otherwise `"<scheme> " + <expr>`. Going the other way it takes the credential out of `f"Bearer {KEY}"` or `"Bearer " + KEY`.
  - `auth_move` skips everything when any auth site of the API is not a literal, when the target keyword is not a dict literal, or when the result would not parse.
  - `pagination` never edits. Its suggestion lists the old loop and a valid-Python sketch of the new one (`base_params` stands for the parameters you send today).
- **D65. `run_fix`.**
  - Findings are planned in classification order; an edit that overlaps an earlier fix leaves its finding in `remaining` ("conflicts with another fix").
  - The fresh-scan check (every fixed finding must be SAFE) runs before the verify command, so a fix that did nothing is rolled back without running the tests.
  - A timeout, or a verify command that cannot start, also rolls back. `FixOutcome` gained `verify_output` (the last 40 lines, redacted) for the CLI to show.
  - `fix.patch` is written on every run: empty when nothing was edited, the attempted diff when everything was rolled back. Credentials set in the config are shown as `***` in it, so a patch with a hard-coded key is for reading, not for `git apply`.
  - `use_llm=True` raises `NotImplementedError` and `fix --llm` exits 2, until phase 9.
- **D66. Commands.**
  - `fix` exits 2 with "run driftpilot check first" if a baseline has no observed contract, and also when there are no baselines at all.
  - `check` now fills each finding's `suggestion` (rename and type changes show `before -> after` per place; auth shows the entry to move; pagination shows the new loop), so reports carry the suggestions.
  - `fix` prints what was fixed, what remains with its note and suggestion, the tail of a failing verify output, and the patch path; with no verify command configured it says the fix was not tested.
  - Public additions: `classify.type_rule`, `classify.uses_placement`, `usage.line_starts`.

Verification pass over phases 0-7 (2026-12-16), requested by the user before phase 8. Pending user review.

- **D67. What was checked, and what it found.**
  - *Python 3.10.* Only 3.14 is installed here, so 3.10 was checked statically: `vermin` reports a minimum of 3.10 for `src`, `demo` and `tests`, and every file parses with `ast.parse(feature_version=(3, 10))`. The suite has not been run on 3.10 itself; CI should do that.
  - *Packaging.* A non-editable `pip install .` into a clean venv contains every module (including `fixers/`), `driftpilot` and `python -m driftpilot` run from another directory, and the **whole suite passes against the installed wheel** (`.[dev,demo]`, 618 tests, ruff clean).
  - *Coverage.* A branch-coverage run showed 94%; untested behavior was added to `tests/test_coverage_gaps.py` (44 tests) and coverage is now 96%. What remains is defensive code (OS read/write errors, impossible states).
  - *One real bug.* `x = rows.pop()` on a tracked JSON array dropped the element silently, which D61 had said could not happen. It now evaluates to the element and records a read of `$.data[]` (access `get`).
  - *Behaviors now covered that were only documented:* a later page that fails keeps the pages already read (connection error, HTTP error, non-JSON) and logs without the secret; a provider that repeats a page does not loop; offset paging stops at `total`; an alternative auth that fails differently does not end the search; an invalid base URL is a ConfigError; `handler` is rejected on http endpoints; `max_array_items < 0` raises; `check` against a webhook's sample files; `accept` refuses a failed probe and moves nothing; `fix` without baselines exits 2; a failing verify command's output is shown with the credential redacted; the CLI does not crash on an ASCII or cp1252 terminal and shows `->`; `auth_move` in a client constructor with `**` options; a file that cannot be read or is too deep to analyse is skipped with a warning.
  - *Live run.* The v1 to v2 to v3 flow was run again against a real uvicorn server with the demo's own pytest as the verify command, after these changes: same results as in phase 7.

Phase 8 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D68. What one response is trusted to show.**
  - The response is turned into a one-sample contract that borrows the baseline's auth and pagination (probes judge those), diffed, and filtered to the five kinds of §4.12.
  - A non-2xx response reports `status_changed` only: an error body's shape says nothing about the success shape.
  - `field_removed` and `field_renamed` also need a baseline presence of at least 0.99 for the old path. Without that, a field the baseline saw in only some objects, appearing in a rename pair with a field the response happens to have, would give a false rename.
  - A non-JSON body, an unmatched URL, an endpoint without a baseline and a method other than the endpoint's are ignored, as specified.
- **D69. Matching and logging.**
  - Without `api=`, the API is the one whose `base_url` host and port equal the request's. With `api=`, the host is not checked.
  - The base URL's path is a prefix: a request outside it matches nothing. A template such as `/invoices/{id}` matches one segment per parameter, and the most specific template wins.
  - An event's `path_template` is the configured template (`null` for a webhook), never the real path, which may hold an id.
  - A fingerprint is recorded only after its line was written, so a failed write is retried by the next response. The log is guarded by a lock. Damaged lines in `events.jsonl` are skipped when it is read.
  - Logging inside the hook records only the exception's type name, not its message, because an httpx error message can contain a URL with a secret. If the hook cannot be added, or the config or a baseline cannot be loaded, `instrument` logs a warning and returns the client unchanged.
  - Public additions: `watch.runtime_findings` (used by `check`), `classify(..., source=)`.
- **D70. `observe()`.** A payload that is not JSON at all (an arbitrary Python object, or a `bytes`/`str` body that does not parse) gives `[]`. A `bytes`, `bytearray` or `str` body is parsed first, because that is what a web framework hands over; without that, a raw body would be reported as drift at `$`. A JSON value that is not an object (`5`, `[]`, `None`) is reported as drift at `$`: a webhook that stopped sending an object has changed. The drift is returned even if the event cannot be written.
- **D71. `check --events`.**
  - Runtime changes are classified with `source="runtime"`. Changes whose id the probe already reported are dropped (the probe finding wins), repeated ids are shown once, and a change is dropped if it no longer differs from the current baseline: it was accepted, or the baseline never had that field. Without this, an old event would reappear after every `accept`.
  - A missing events file is a warning and the check goes on. Events are not read unless `--events` is given.
  - Runtime findings are marked `(runtime)` in the terminal and `**Source:** runtime` in Markdown, and count towards `--fail-on`.
  - A runtime rename is scored from one response's example hashes and is often below the 0.7 auto-fix threshold, so it is usually `assisted`.
- **D72. Webhook handlers.** A `handler` binds the first parameter of a top-level function in a file under `code.paths` to the webhook's whole payload (`$`). `scan` warns if the file is not under the code paths or the function is missing or has no parameter. `fix` can edit a handler like any other code.

Review of the four Phase 8 choices (2026-12-16), requested by the user before phase 9. Each was checked against the code's behavior. Pending user review.

- **D73. Outages are not drift (a deviation from §4.12, which lists `status_changed` without exception).** Checked first: one `503` in real traffic became a BREAKING runtime finding, stayed in `events.jsonl`, and failed `check --fail-on breaking` on every later run until the file was deleted. `observe` and the hook now ignore responses with status 500 or above, and 408, 425 and 429. A `401`, `403`, `404`, `410` or a redirect still counts: they mean auth moved, the endpoint went, or the URL changed.
- **D74. Runtime findings are advisory for `fix`.** `fix` works from probe contracts (§4.13), so a runtime-only finding that says `auto / type_coerce` cannot be applied until a probe sees the change too. The Markdown report now says so on each runtime finding. The rename confidence from one response being low (often `assisted`) is kept: it is a property of one small sample, and the probe's contract rates the same change higher.
- **D75. `observe()` accepts raw bodies** (see D70).
- **D76. A missing `--events` file stays a warning.** The watcher creates the file only when it sees drift, so "no file" is normal in a quiet week. The warning now says that, so a typo in the path is easy to spot.

Phase 9 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D77. The call was checked against the real SDK, and needed no change.** The `anthropic` package (2.21 at the time) was installed in a throwaway environment and then removed again. Findings:
  - `client.beta.messages.parse` accepts `betas`, `fallbacks` and `output_format`, and has no `temperature`, `top_p` or `top_k` parameter at all. The skill documentation calls `output_format` deprecated on `messages.create`, but it is the documented argument of the `parse` helper.
  - Run through the real SDK against a mock transport, the request is `POST /v1/messages` with the header `anthropic-beta: server-side-fallback-2026-07-01` and a body of `model` (`claude-opus-5-5`), `max_tokens`, `messages`, `fallbacks: "default"` and `output_config.format` (a JSON schema made from `FixProposal`). A realistic response parses into `parsed_output`; a `refusal` response carries `stop_details.category`.
  - **`anthropic.Anthropic()` is constructed without error when no credentials exist and fails only at the first request**, with a `TypeError("Could not resolve authentication method ...")`. "LLM unavailable" must therefore also be detected at request time; see D79.
  - The SDK is built on `httpx2`, not `httpx`; driftpilot never hands it an HTTP client, so nothing changes for us.
- **D78. Where the stage sits in `run_fix`.**
  - Mechanical fixes first. With `use_llm`, the state is then re-scanned and re-classified (file bytes and spans changed), and the assisted BREAKING/RISKY findings that remain go to Claude. Their edits are applied against the hashes of that fresh scan. `backup` keeps the original bytes of every file, so one restore undoes both stages.
  - Every finding counted as fixed (mechanical or Claude's) must then be SAFE on yet another fresh scan, and the verify command must pass; otherwise everything is rolled back. A Claude proposal that parses but does not resolve its finding therefore rolls back the mechanical fixes too, and the tests are not even run.
  - A **dry run never calls Claude** (it costs money and the re-scan it needs would need written files); the assisted findings say so in their note.
  - The client is created lazily, at the first request, so nothing is created when no finding needs drafting. `llm_client_factory=None` means `fixers.llm.default_client_factory`, looked up at call time.
- **D79. Failure handling.** Nothing here may crash or raise into the caller.
  - A factory that fails (the package is missing, any exception), or a request that shows there are no credentials (`AuthenticationError`, `PermissionDeniedError`, or the SDK's `TypeError` above), marks every remaining assisted finding `LLM unavailable: <reason>` and stops asking, so a missing key costs one attempt. The reason names `pip install 'driftpilot[llm]'` or `ant auth login` / `ANTHROPIC_API_KEY`.
  - Any other error (rate limit, 5xx after the SDK's own retries, a bad request) is noted for that function only (`LLM request failed: <type>`), and the other functions are still tried.
  - A refusal is checked before `parsed_output` is read and gives no edit and the note `Claude declined to propose a fix (<category>)`. A cut-off answer (`max_tokens`) and an empty one have their own notes.
  - These cases leave the finding in `remaining` and roll nothing back: no Claude edit was applied.
- **D80. Grouping and validation.**
  - A finding is placed from its usages: the innermost function that contains each usage line. One request goes to each (file, function) with all the findings in it. A finding with a use outside any function, or in a file that changed since the scan, is not sent (`... is outside any function`). A finding counts as fixed only if *every* function it touches was rewritten; functions that serve no fixed finding are left alone.
  - The replaced range is the whole `def` (decorators stay), extended over a trailing `# comment` on its last line, which is not part of the AST node (otherwise a proposal that keeps the comment, as asked, would duplicate it).
  - A proposal is rejected, with the reason as the note, unless: the name equals the original and the function it defines has that name; it parses; it contains exactly one top-level function and nothing else; it has no decorators; `def`/`async def` matches; the parameters match by kind and name and by the number of defaults (annotations and default values may differ); and it adds no import. Continuation lines get the original's whitespace before `def` (tabs or spaces), the file's line ending is kept (CRLF stays CRLF), and the whole file must still parse (`apply_edits`).
  - The prompt holds, per finding, the change (kind, endpoint, paths, old and new as JSON, rename confidence, `details`, the suggestion sketch), the observed contract's paths and types, the function source, and the rules (same name and parameters, minimal change, no imports, only the function, explain in `explanation`). It is passed through `report.redact` with every configured credential; so are Claude's explanation, the patch and all notes.
- **D81. A gap in S1 was closed.** `FixOutcome.patch` returned the unredacted diff (only the file was redacted), so a caller that printed it could leak a credential written in the code. It is redacted now, in memory too.
- **D82. Two phase 7 tests were replaced, as D65 said they would be.** `test_run_fix_refuses_llm_until_phase_9` and `test_fix_llm_flag_is_refused_by_the_cli` asserted the placeholder behavior (`use_llm=True` raises; `fix --llm` exits 2) that this phase exists to replace. Rule 4 forbids changing earlier tests, so the change is recorded here: they are now `test_run_fix_with_llm_and_nothing_to_draft_asks_for_no_client` and `test_fix_llm_flag_is_accepted_by_the_cli`, and the new behavior is covered in `tests/test_llm.py`. No other earlier test changed.
- **D83. Live check of §5.4.** Against a live server, with the demo's own pytest as the verify command and only the Claude call faked: v2 `fix`, `accept`, v3 `check`, then `fix --llm`. The auth move and Claude's paging loop were applied after one request, the consumer tests went from failing to passing, and the next `check` was clean.

Phase 10 implementation notes (2026-12-16). These are additions within the spec; nothing specified was renamed or removed. Pending user review.

- **D84. How the e2e tests are organised.** The stages of section 5.4 depend on each other (v2 `fix` needs v2 `check`, and so on), so a module-scoped fixture runs the whole flow once against one uvicorn server (a free port, `/healthz` wait of up to 15 s, stopped in the finalizer) and records every step's exit code and output. `test_full_flow_v1_v2_v3`, `test_demo_sources_untouched` and `test_no_artifact_contains_secret` assert on that record, so the flow runs once, not three times. `test_run_demo_script` and `test_workflow_example_valid` stand alone. Rule 3 asks to watch the tests fail first: the three flow tests passed on their first run, because phases 0-9 already implement everything they check; only the `run_demo.py` and workflow tests failed until the deliverables existed.
- **D85. `run_demo.py` details the spec leaves open.**
  - It runs 20 checks (exit codes, the BREAKING/SAFE counts, the fix plans of each finding, the edited text of `billing.py`, the byte-identical rollback, the pagination suggestion), prints each command with its output and exit code, and ends with a checklist. It exits 0 only if every check passed, 1 otherwise (an unexpected exception is reported as a failed check).
  - The default `--port` is a free port. `demo/.work/` is deleted at the end unless `--keep`; the server is stopped in `finally`.
  - Child processes write in the encoding of the script's own stdout (`PYTHONIOENCODING`), so on a legacy Windows code page the CLI's ASCII fallback (D36) applies, instead of `?` for every box character.
  - `--llm` runs `fix --llm` after the v3 rollback. If the output says `LLM unavailable` the step is shown as skipped; otherwise it must exit 0 with the consumer tests passing, and then counts as a check.
- **D86. The workflow example.** Beyond the spec: after a `fix` that kept a patch it runs `driftpilot accept`, so the pull request also carries the new baseline; it gives `check`'s exit code to later steps (`set +e`) instead of failing at once, so exit 2 (a tool error) and exit 1 with a failed or empty fix both upload `.driftpilot/reports/` as an artifact and fail the job; it uses `pip install driftpilot` and a repository secret for the sandbox key.
- **D87. README pass.**
  - The example `check` output is now real output (light box borders, `.driftpilot/reports/drift-report.md`), where it showed heavy borders and a mixed-slash path.
  - The Status banner says what has and has not been exercised for real (Python 3.10, the live Anthropic API).
  - The Demo section documents the `run_demo.py` flags and the CI section describes the real workflow.
  - Checked mechanically: both YAML blocks load through `load_config` (the config reference with `<api-name>` replaced), and every flag in the CLI reference exists in `--help`.

Extras added after phase 10 (2026-12-16), at the user's request for something to "run and see". Not part of any phase; nothing specified changed. Pending user review.

- **D88. Three demo front ends, all built on the real CLI.**
  - `demo/live_demo.py`: an interactive local page. One FastAPI server hosts the PayFlow provider (mounted at `/payflow`) and the page; buttons switch the provider version and run the app, its tests and `snapshot`/`check`/`fix`/`accept` as subprocesses in a scratch copy (`demo/.live/`, gitignored, removed on exit, `--workdir` to move it). It binds `127.0.0.1` only and runs one command at a time (409 otherwise). Covered by `test_e2e::test_live_demo_page_end_to_end`, which drives its HTTP API through v1, the v2 fix, the v3 rollback and `reset`; that test found a real `global` ordering bug in `main`.
  - `demo/make_showcase.py`: runs the real flow once and writes `demo/showcase.html` (a self-contained page: API responses, app output, findings, patches). The demo key is replaced by `***` in all text.
  - `pyproject.toml` gets a per-file `E501` exemption for these two files, because they embed CSS, HTML and JavaScript.

Agent-driven demo, Groq backend, `fix --llm-only` and `pr` (2026-12-16). Added at the user's request ("move from a deterministic app to an agent-driven one: the agent must change the code and give a PR; build a dummy app with its own external API; fully LLM-assisted; keep the current demo"). Not part of any phase; the PayFlow demo, every earlier test and every earlier interface are unchanged. §4.3, §4.13 and §8 were updated to match. **Pending user review.**

- **D89. Groq as a second model backend (deviation from Phase 9, which said the model is Claude through the `anthropic` package).** The user chose Groq (an open-model API with an OpenAI-compatible chat endpoint) and supplied a key. `llm.provider: groq` selects it.
  - *No new dependency (rule 9).* `fixers/groq.py` talks plain HTTPS through `httpx`, which was already required. `GroqClient` exposes the one method the LLM stage already calls, `client.beta.messages.parse(...)`, so prompt building, validation, the re-scan, the verify command and the rollback are the same code for both providers. `betas` and `fallbacks` (Claude-only) are accepted and ignored.
  - *Defaults checked live, not assumed.* The model list of the user's key (2026-12-16) offered `openai/gpt-oss-120b` and `qwen/qwen3.8-27b` as chat models; the default is `openai/gpt-oss-120b`. Both `json_schema` (strict) and `json_object` response formats worked; the client asks for the schema and falls back to `json_object` if a model rejects it.
  - *Credentials (S1).* The key comes from `GROQ_API_KEY` only (`GROQ_BASE_URL` moves the endpoint, which the tests use). It is never read from the config, never put in a prompt, log, repr or error message (a server message that echoes it is scrubbed). A 401/403 is reported as `LLM unavailable` with no retry; 429 and 5xx are retried after the server's `retry-after` (capped at 30 s) up to 3 times.
  - *Privacy.* With any provider the function source (and, on a retry, the tests' output) leaves the machine; the README now says so in plain words.
  - *Tests (S9).* `tests/test_groq.py` uses `httpx.MockTransport` only. The only real Groq calls are the ones `demo/agentic/run_agentic_demo.py` makes when a person runs it.
  - *Wording.* Notes name the model that did the work (`fixed by openai/gpt-oss-120b: ...`); for Claude they still read `fixed by Claude: ...`.
- **D90. `fix --llm-only` and the retry loop.** `run_fix` gained optional keyword parameters `llm_only` and `llm_attempts` (rule 2 allows this); `FixOutcome` gained `llm_fixed`, `attempts`, `drafts` and `rescan_output`.
  - *`--llm-only`* skips the rule-based fixers: every BREAKING/RISKY finding with an `auto` or `assisted` plan goes to the model, grouped by function as before. Findings with plan `none` are left alone. A dry run never calls the model, as before (S8 unchanged: no client without the flag).
  - *Retry.* If nothing was kept and the model's own work is what failed (the re-scan still rates a finding unsafe, the tests fail, or a proposal was rejected), the whole fix runs again, up to `llm.attempts` times. **Every attempt starts from the original files** (the previous one was rolled back byte for byte), so what is finally kept is always proven. The next request carries: the reason, the tail of the tests' output, which findings the re-scan still saw and where, and the model's own rolled-back code for that function.
  - *Why those three pieces of feedback.* Live runs showed the model making the same mistake (treating a weight in grams as kilograms) and a re-scan failure that the CLI explained with one unhelpful sentence. In debugging runs the model corrected the unit mistake on the second attempt once it saw the failing test output. Whether also showing it its own rolled-back code helps further was **not measured**; it was added because it costs little and the model otherwise starts from scratch each time. No retry happens when something was already kept.
  - *Not changed.* The gates, the all-or-nothing rollback (S5) and the hash checks are exactly those of Phase 7/9.
- **D91. `driftpilot pr` and `reports/last-fix.json`.** The spec stops at "fix" and leaves the pull request to the CI example; this adds the step as a command. It uses `git` (and `gh` only with `--push`) through an injectable runner.
  - *Safety.* It stages **only `.py` files under `code.paths` that `fix` changed** (a tracked `.pyc` that changed because the app ran is not staged; this was a real bug, found by the live demo and covered by `test_pr_commits_python_sources_only`). It refuses when anything else is staged, when the branch name is invalid or taken, when there is nothing to commit, and outside a git repository. It never force-pushes, merges, approves or edits history; `--push` opens a **draft**. The description and commit message are redacted (S1). The new branch is checked out; no commit is added to the previous one.
  - *The fix record.* A clean `check` after a good fix rewrites `drift-report.json` with nothing in it, so `pr` had nothing to describe (found by the live demo). `fix` now writes `reports/last-fix.json` (the findings it kept, the model's notes, the attempt count) when it kept something, and `pr` prefers it over the drift report. It is written only when something was kept, so a later failed run cannot overwrite a good record whose changes are still uncommitted.
- **D92. The agent-driven demo (`demo/agentic/`).** ParcelHub (our own fake shipping API, v1/v2/v3) and ShipDesk (a dispatch-board app: `dispatch.py` reads the API, `render.py` and `main.py` do not). The drift is chosen so that rules cannot follow it: a rename plus two structural changes, one with a **unit change** (kilograms to grams) that a naive rename gets wrong, then auth and paging. `run_agentic_demo.py` runs v1, v2 and v3 in a scratch git repository and needs `GROQ_API_KEY`; it is not part of the gate (no key, and a model call is not repeatable). It exits 2 with instructions without a key.
- **D93. What the live runs showed (honest record, not a reliability claim).** Five runs of the whole demo with `openai/gpt-oss-120b` on 2026-12-16, during development, before and after the changes above: two ended with every attempt rolled back at the v2 fix (once the model kept the grams mistake, once the re-scan rejected its code three times, for a reason that was not recorded); one fixed v2 in one attempt, but its later stages were not recorded; one fixed v2 on the third attempt and then exposed the `pr` bug above; the last, after that fix, passed all 23 checks (v2 and v3 fixed by the model alone, two branches, two descriptions). The safety net held in every failed run (files restored byte for byte, nothing committed). A model that never gets it right is rolled back, not merged, which is the design; but it means this demo can fail for reasons that are not bugs. Treat the pass rate as unmeasured: the plan in `reports/Agent driven API drift PR bot.md` says to build an eval set first.
- **D94. Order Hub: the repository agent live in an editor, and its master test (2026-12-17).** Requested by the user: a demo app with many API dependencies where the agent, not a script, scans the repository and patches it in real time with notes, doubling as the agent's master test. Not part of any phase; nothing specified was renamed or removed. **Pending user review.**
  - *Agent changes (opt-in).* `run(..., notes=None, apply=False)`: `notes(kind, text)` receives live progress (drift, direct calls, each tool with the model's one-line note, plan, edit, test, verification, outcome), redacted like the report. `apply=True` writes a candidate into the checkout **only when verified**, after re-checking every source hash against the snapshot, all files or none (`service.apply_candidate`); a changed checkout or an unverified candidate is never applied. CLI: `agent run --apply --quiet`. The GUIDE asks the model to put a short note in `value` for tools that ignore it (no schema change). `DRIFTPILOT_WSL_DISTRO` names the WSL distro on Windows (default `Ubuntu`; validated).
  - *Demo (`demo/orderhub/`).* Six fake APIs on `127.0.0.1:8770` (fixed: the app's base URLs are literal so the agent's index can match them), an app template with a different client pattern per API, and `incidents.py`: each API's v1/v2 data, the app's replay test, held-out checks, and (tests only) a reference fix and a plausible wrong fix. `python -m demo.orderhub setup|serve|drift|undo|status|reset|master`. The workspace `demo/.hub/` is gitignored; `setup` copies the Groq key from the repository `.env` into the workspace's gitignored `.env`, because the agent reads `.env` from the checkout.
  - *Two design choices.* The app's tests replay recorded responses through a stand-in `httpx` module (the sandbox has no third-party packages). A drift re-records that API's test from the v2 response: backwards compatibility with v1 is **not** required, because the classic fresh scan rates any remaining subscript read of a removed field as BREAKING and would reject a correct dual-shape fix for a reason unrelated to correctness.
  - *A limit it shows.* `driftpilot check` rates these changes SAFE ("no code reads this field"): the classic scanner does not follow values across modules (D10), so the fresh-scan gate is weak here and acceptance rests on the held-out checks. The agent found the readers anyway.
