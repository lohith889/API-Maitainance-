"""Static usage scanner (CLAUDE.md section 4.8).

Parses Python source with ``ast`` (code is never executed) and finds, for each configured
endpoint: where it is called, which fields of the response are read, *how* each value is used
(concatenated, formatted, compared, ...), where auth is passed and where pagination loops are.

Every location is an absolute byte span into the file's bytes. Spans are built from AST
``lineno``/``col_offset`` (a UTF-8 byte offset within its line) plus a table of line-start byte
offsets made from the raw bytes, so CRLF files, BOMs and non-ASCII text are exact. Spans are only
valid for the bytes that were scanned: ``UsageIndex.file_hashes`` records their sha256 and the
fixers check it before touching a file.

Values are followed within a module: assignments, loops, comprehensions, ``extend``/``+=``/
``append``, the value-preserving builtins (``list``, ``sorted``, ``enumerate``, ``zip``, ``max``,
``next``, ``dict`` ...), lambdas passed to ``key=``/``map``/``filter``, lists and dicts built from
tracked values, and calls to the module's own top-level functions (their returns and parameters).
A function sees the names of its enclosing scopes.

Nothing is dropped silently. Classes and methods are not followed, nor are calls into other
first-party modules, ``itertools``-style rearrangers, or values returned from methods and nested
functions; a response that reaches one of them is recorded as an unresolved read, which the
classifier treats as RISKY (S7).
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import io
import os
import re
import tokenize
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple

from driftpilot.config import DriftConfig
from driftpilot.shape import ROOT, child_item, child_key

Access = Literal["subscript", "get", "none"]
Context = Literal[
    "concat_str",
    "arithmetic",
    "add_unknown",
    "format",
    "numeric_cast",
    "compare",
    "iterate",
    "passed",
    "bool_test",
    "stored",
    "other",
]

_HTTP_METHODS = frozenset({"get", "head", "post", "put", "patch", "delete"})
_REQUEST_PARAMS = ("page", "cursor", "offset", "page_token", "starting_after")
_RESPONSE_FIELDS = (
    "has_more",
    "next_cursor",
    "next_page_token",
    "next",
    "cursor",
    "page",
    "offset",
)
_NUMERIC_CASTS = frozenset({"int", "float", "Decimal", "round"})
_DICT_VIEWS = frozenset({"items", "values", "keys"})
_SKIPPED_DIRS = frozenset({"__pycache__", ".git", ".hg", ".venv", "venv", "node_modules", ".tox"})
# Kinds of value that pass through list(), sorted(), reversed()... unchanged.
_SEQUENCES = frozenset({"tracked", "list", "pairs"})
# Containers the scanner follows: a "list" or "map" inside another one is not representable.
_NESTED = frozenset({"list", "map", "pairs"})
# Everything that carries response data and can be lost.
_CARRIERS = frozenset({"resp", "raw", "tracked", "list", "map", "pairs"})
# Calls that rearrange their arguments in ways the scanner does not model.
_REARRANGERS = frozenset(
    {
        "chain",
        "islice",
        "groupby",
        "accumulate",
        "starmap",
        "zip_longest",
        "product",
        "permutations",
        "combinations",
        "cycle",
        "tee",
        "partial",
        "itemgetter",
        "attrgetter",
        "getattr",
        "vars",
    }
)
_MAX_ROUNDS = 10  # fixed-point rounds inside one scope
_MAX_FLOW_ROUNDS = 5  # rounds of interprocedural flow (rule E)
_MAX_PATH_LEN = 512  # stops `x = x["a"]` loops from growing paths forever


# --------------------------------------------------------------------------- public records


@dataclass(frozen=True)
class Span:
    start: int
    end: int


@dataclass(frozen=True)
class EndpointRef:
    api: str
    endpoint_id: str
    method: str
    path: str


@dataclass(frozen=True)
class CallSite:
    file: Path
    line: int
    col: int
    api: str
    endpoint_id: str
    method: str
    span: Span
    function: str | None


@dataclass(frozen=True)
class FieldRead:
    file: Path
    line: int
    col: int
    api: str
    endpoint_id: str
    path: str | None  # None = unresolved
    access: Access
    context: Context
    key_span: Span | None  # string literal of the last key, quotes included: '"amount"'
    expr_span: Span  # the whole read expression: 'inv["number"]' (or the name, for access "none")
    function_span: Span | None  # enclosing def; None at module level
    reason: str | None = None  # path None: "dynamic_key" | "passed_out_of_module" | ...
    # path None only: the path of the value that was lost, when known. Reads at that path or
    # below it may be missing from the index; reads elsewhere are not affected. None = unknown.
    lost_path: str | None = None


@dataclass(frozen=True)
class AuthSite:
    file: Path
    line: int
    api: str
    call_span: Span
    kwarg: Literal["params", "headers"]
    key: str
    literal: bool


@dataclass(frozen=True)
class PaginationSite:
    file: Path
    line: int
    api: str
    endpoint_id: str
    loop_span: Span
    request_param: str | None
    response_field: str | None


@dataclass
class UsageIndex:
    call_sites: list[CallSite] = field(default_factory=list)
    reads: list[FieldRead] = field(default_factory=list)
    auth_sites: list[AuthSite] = field(default_factory=list)
    pagination_sites: list[PaginationSite] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    file_hashes: dict[Path, str] = field(default_factory=dict)  # sha256 of the bytes scanned

    def reads_for(self, api: str, endpoint_id: str) -> list[FieldRead]:
        return [r for r in self.reads if r.api == api and r.endpoint_id == endpoint_id]

    def used_endpoints(self) -> set[tuple[str, str]]:
        """Endpoints with a call site or any read (webhook handlers have reads only)."""
        used = {(s.api, s.endpoint_id) for s in self.call_sites}
        used.update((r.api, r.endpoint_id) for r in self.reads)
        return used

    def extend(self, other: UsageIndex) -> None:
        self.call_sites.extend(other.call_sites)
        self.reads.extend(other.reads)
        self.auth_sites.extend(other.auth_sites)
        self.pagination_sites.extend(other.pagination_sites)
        self.warnings.extend(other.warnings)
        self.file_hashes.update(other.file_hashes)


# --------------------------------------------------------------------------- public functions


def endpoint_refs(cfg: DriftConfig) -> list[EndpointRef]:
    """The http endpoints to look for, in config order (webhooks have no URL to match)."""
    return [
        EndpointRef(api_name, ep.id, ep.method, ep.path)
        for api_name, api in cfg.apis.items()
        for ep in api.endpoints
        if ep.kind == "http" and ep.path
    ]


def scan(cfg: DriftConfig) -> UsageIndex:
    """Scan every ``*.py`` under ``code.paths``, minus ``code.exclude``."""
    refs = endpoint_refs(cfg)
    auth_keys = {
        api_name: {api.auth.name, *(alt.name for alt in api.auth.alternatives)}
        for api_name, api in cfg.apis.items()
    }
    index = UsageIndex()
    files, first_party, problems = _python_files(cfg)
    index.warnings.extend(problems)
    handlers = _webhook_handlers(cfg)
    scanned: set[Path] = set()
    for file in files:
        try:
            data = file.read_bytes()
        except OSError as exc:
            index.warnings.append(f"{file}: cannot read ({exc.strerror or exc})")
            continue
        scanned.add(file)
        seeds = [seed for handler_file, seed, _ in handlers if handler_file == file]
        index.extend(
            scan_source(
                data, file, refs, auth_keys, first_party_modules=first_party, seeds=seeds
            )
        )
    for handler_file, _, text in handlers:
        if handler_file not in scanned:
            index.warnings.append(
                f"webhook handler {text}: that file is not scanned "
                "(it must be under the code paths)"
            )
    return index


def _webhook_handlers(cfg: DriftConfig) -> list[tuple[Path, tuple[str, str, str, str], str]]:
    """(file, seed, the handler as written) for each webhook endpoint that names a handler.

    The seed binds the handler's first parameter to the whole payload of that webhook.
    """
    handlers = []
    for api_name, api in cfg.apis.items():
        for ep in api.endpoints:
            if ep.kind != "webhook" or not ep.handler:
                continue
            relative, _, function = ep.handler.rpartition(":")
            file = (cfg.config_dir / relative).resolve()
            handlers.append((file, (function, api_name, ep.id, ROOT), ep.handler))
    return handlers


def scan_source(
    source: bytes,
    file: Path,
    endpoints: list[EndpointRef],
    auth_keys: dict[str, set[str]],
    *,
    first_party_modules: set[str] = frozenset(),  # type: ignore[assignment]
    seeds: Sequence[tuple[str, str, str, str]] = (),
) -> UsageIndex:
    """Scan one file's bytes. A file that cannot be parsed yields only a warning.

    ``first_party_modules`` are the top-level module names of the scanned project: a response
    passed to something imported from one of them becomes an unresolved read. Each seed is
    ``(function, api, endpoint_id, path)``: the first parameter of that top-level function holds
    the JSON value at ``path`` of the endpoint's response (a webhook handler's payload).
    """
    index = UsageIndex()
    file = Path(file)
    problem = _unsupported(source)
    tree = None
    if problem is None:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            problem = f"cannot parse ({type(exc).__name__}: {_first_line(exc)})"
    if tree is not None:
        try:
            _FileScanner(
                source,
                file,
                tree,
                endpoints,
                auth_keys,
                index,
                frozenset(first_party_modules),
                tuple(seeds),
            ).run()
        except RecursionError:
            problem = "too deeply nested to scan"
            index = UsageIndex()
    if problem is not None:
        index.warnings.append(f"{file}: skipped, {problem}")
        return index
    index.file_hashes[file] = hashlib.sha256(source).hexdigest()
    return index


# --------------------------------------------------------------------------- file discovery


def _python_files(cfg: DriftConfig) -> tuple[list[Path], set[str], list[str]]:
    """The files to scan, the project's top-level module names, and problems to warn about.

    Module names come from every ``*.py`` under ``code.paths`` (excluded files included: code
    imported from them is still first-party): file stems and the directories above them.
    """
    found: dict[Path, None] = {}
    first_party: set[str] = set()
    problems: list[str] = []
    for root in cfg.code.paths:
        if root.is_file():
            if root.suffix == ".py":
                found[root.resolve()] = None
                first_party.add(root.stem)
        elif root.is_dir():
            for directory, subdirs, names in os.walk(root):  # does not follow directory links
                here = Path(directory)
                subdirs[:] = sorted(
                    d
                    for d in subdirs
                    if d not in _SKIPPED_DIRS and not (here / d / "pyvenv.cfg").exists()
                )
                for name in sorted(names):
                    if not name.endswith(".py"):
                        continue
                    file = here / name
                    found[file.resolve()] = None
                    parts = file.relative_to(root).with_suffix("").parts
                    first_party.update(part for part in parts if part != "__init__")
        else:
            problems.append(f"{root}: code path does not exist")
    patterns = cfg.code.exclude
    kept = [p for p in sorted(found, key=lambda p: p.as_posix()) if not _excluded(p, cfg, patterns)]
    return kept, first_party, problems


def _excluded(path: Path, cfg: DriftConfig, patterns: list[str]) -> bool:
    try:
        relative = path.relative_to(cfg.config_dir.resolve()).as_posix()
    except ValueError:
        relative = path.as_posix()
    # fnmatch's `*` also matches "/", so `src/**/x.py` and `src/*/x.py` behave alike.
    return any(fnmatch.fnmatchcase(relative, pattern) for pattern in patterns)


def _unsupported(source: bytes) -> str | None:
    """Why this file cannot be scanned exactly, or None. Spans assume UTF-8 bytes."""
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(source).readline)
    except (SyntaxError, LookupError) as exc:
        return f"cannot determine the source encoding ({_first_line(exc)})"
    if encoding not in ("utf-8", "utf-8-sig"):
        return f"source encoding {encoding!r} is not supported (only UTF-8)"
    return None


def _first_line(exc: BaseException) -> str:
    return (str(exc).splitlines() or [""])[0]


# --------------------------------------------------------------------------- analysis


class _Val(NamedTuple):
    """A value the scanner follows: a response, or part of a response's JSON body."""

    # resp:    an HTTP response
    # raw:     its body as text/bytes (json.loads turns it into a tracked root)
    # tracked: the JSON value at ``path``
    # list:    a list/tuple/set whose elements are the tracked value at ``path``
    # map:     a dict whose values are the tracked value at ``path``
    # pairs:   a sequence of tuples that hold the tracked value at ``path`` (enumerate, zip)
    kind: Literal["resp", "raw", "tracked", "list", "map", "pairs"]
    api: str
    endpoint_id: str
    path: str | None  # every kind but resp and raw


class _Callback(NamedTuple):
    """A callable applied to the elements of iterables (``key=``, map, filter, reduce)."""

    fn: ast.expr
    # for each positional parameter of ``fn``: the (expression, "item" | "value") it receives
    params: tuple[tuple[tuple[ast.expr, str], ...], ...]


class _Template(NamedTuple):
    ref: EndpointRef
    pattern: re.Pattern[str]
    literal_len: int


class _Scope:
    def __init__(self, node: ast.AST, parent: _Scope | None) -> None:
        self.node = node
        self.parent = parent
        self.is_class = isinstance(node, ast.ClassDef)
        self.function: ast.FunctionDef | ast.AsyncFunctionDef | None = (
            node
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            else (parent.function if parent is not None and self.is_class else None)
        )
        self.nodes: list[ast.AST] = []
        self.locals: set[str] = set()
        self.http_methods: dict[str, str] = {}
        self.declared_global: set[str] = set()
        self.env: dict[str, set[_Val]] = {}
        # (scope that owns the name, name, expression, mode): the name is bound to the value
        # ("value"), its elements ("item"), the value added to a list ("extend") or a list of
        # the value ("append")
        self.binds: list[tuple[_Scope, str, ast.expr, str]] = []
        # values stored where the scanner cannot follow them: attributes, dicts, unpacking
        # (expression, "value" | "item", kinds that count as lost; None means every kind)
        self.stores: list[tuple[ast.expr, str, frozenset[str] | None]] = []
        self.cache: dict[ast.AST, frozenset[_Val]] = {}
        self.frozen = False
        # interprocedural flow
        self.returns: set[_Val] = set()
        # (expression, "return" | "yield" | "yieldfrom")
        self.return_exprs: list[tuple[ast.expr, str]] = []
        self.positional: list[str] = []  # parameter names a positional argument can bind
        self.keyword: set[str] = set()  # parameter names a keyword argument can bind
        self.imports: dict[str, bool] = {}  # imported name -> from a first-party module
        self.class_names: set[str] = set()  # classes defined in this scope
        self.method_names: set[str] = set()  # class scopes: the methods
        self.list_names: set[str] = set()  # names assigned a list somewhere in this scope

    def owner(self, name: str) -> _Scope | None:
        scope: _Scope | None = self
        while scope is not None:
            # a class body's names are not visible from the functions inside it
            if (scope is self or not scope.is_class) and name in scope.locals:
                return scope
            scope = scope.parent
        return None


class _FileScanner:
    def __init__(
        self,
        source: bytes,
        file: Path,
        tree: ast.Module,
        endpoints: list[EndpointRef],
        auth_keys: dict[str, set[str]],
        index: UsageIndex,
        first_party: frozenset[str] = frozenset(),
        seeds: tuple[tuple[str, str, str, str], ...] = (),
    ) -> None:
        self.source = source
        self.seeds = seeds
        self.first_party = first_party
        self.file = file
        self.tree = tree
        self.auth_keys = auth_keys
        self.index = index
        self.templates = [_compile_template(ref) for ref in endpoints]
        self.parent: dict[ast.AST, ast.AST] = {}
        self.line_starts = _line_starts(source)
        self.module_consts: dict[str, str | None] = {}
        self.scopes: list[_Scope] = []
        self.call_ref: dict[ast.Call, EndpointRef] = {}
        self.call_scope: dict[ast.Call, _Scope] = {}
        self.functions: dict[str, _Scope] = {}  # unambiguous top-level functions by name
        self.hof_lambdas: set[ast.Lambda] = set()  # lambdas bound as key=/map/filter callbacks
        # (scope of the call, function name node, callback): module functions used as callbacks
        self.fn_callbacks: list[tuple[_Scope, ast.Name, _Callback]] = []
        self.current: _Scope | None = None  # the scope whose reads are being emitted
        self.seen_reads: set[tuple] = set()

    # ---- driver

    def run(self) -> None:
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
        self._collect_module_consts()
        self._build_scopes()
        self._index_functions()
        for scope in self.scopes:
            self._match_calls(scope)
        for scope in self.scopes:
            self._collect_bindings(scope)
        self._seed_parameters()
        self._solve_all()
        for scope in self.scopes:
            self.current = scope
            self._emit_reads(scope)
        self._emit_auth_sites()
        self._emit_pagination_sites()
        self._sort()

    def _seed_parameters(self) -> None:
        """Bind a handler's first parameter to the payload its caller will pass (a webhook)."""
        for function, api, endpoint_id, path in self.seeds:
            target = self.functions.get(function)
            if target is None or not target.positional:
                self.index.warnings.append(
                    f"{self.file}: webhook handler {function!r} is not a top-level function "
                    "with a parameter for the payload"
                )
                continue
            payload = _Val("tracked", api, endpoint_id, path)
            target.env.setdefault(target.positional[0], set()).add(payload)

    def _sort(self) -> None:
        idx = self.index
        idx.call_sites.sort(key=lambda s: (s.line, s.col, s.endpoint_id))
        idx.reads.sort(
            key=lambda r: (r.line, r.col, r.expr_span.end, r.path or "", r.access, r.endpoint_id)
        )
        idx.auth_sites.sort(key=lambda s: (s.line, s.api, s.kwarg, s.key))
        idx.pagination_sites.sort(key=lambda s: (s.line, s.endpoint_id))

    # ---- positions

    def span(self, node: ast.AST) -> Span:
        return Span(
            self.line_starts[node.lineno - 1] + node.col_offset,  # type: ignore[attr-defined]
            self.line_starts[node.end_lineno - 1] + node.end_col_offset,  # type: ignore[attr-defined]
        )

    # ---- scopes

    def _collect_module_consts(self) -> None:
        for stmt in self.tree.body:
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(stmt, ast.Assign):
                targets, value = stmt.targets, stmt.value
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                targets, value = [stmt.target], stmt.value
            for target in targets:
                if isinstance(target, ast.Name):
                    text = value.value if _is_str(value) else None  # type: ignore[union-attr]
                    if target.id in self.module_consts and self.module_consts[target.id] != text:
                        text = None  # rebound to something else: not a constant
                    self.module_consts[target.id] = text

    def _build_scopes(self) -> None:
        queue = [_Scope(self.tree, None)]
        while queue:
            scope = queue.pop(0)
            self.scopes.append(scope)
            stack = list(reversed(_scope_body(scope.node)))
            while stack:
                node = stack.pop()
                scope.nodes.append(node)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    queue.append(_Scope(node, scope))
                    scope.locals.add(node.name)
                    if isinstance(node, ast.ClassDef):
                        scope.class_names.add(node.name)
                    elif scope.is_class:
                        scope.method_names.add(node.name)
                    stack.extend(reversed(_header_exprs(node)))
                    continue
                stack.extend(reversed(list(ast.iter_child_nodes(node))))
            self._collect_locals(scope)

    def _collect_locals(self, scope: _Scope) -> None:
        node = scope.node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg is not None:
                    scope.locals.add(arg.arg)
            scope.positional = [a.arg for a in (*args.posonlyargs, *args.args)]
            scope.keyword = {a.arg for a in (*args.args, *args.kwonlyargs)}
        for n in scope.nodes:
            if isinstance(n, (ast.Global, ast.Nonlocal)):
                scope.declared_global.update(n.names)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                scope.locals.add(n.id)
            elif isinstance(n, ast.Import):
                for alias in n.names:
                    name = (alias.asname or alias.name).split(".")[0]
                    scope.locals.add(name)
                    scope.imports[name] = alias.name.split(".")[0] in self.first_party
            elif isinstance(n, ast.ImportFrom):
                first_party = n.level > 0 or (n.module or "").split(".")[0] in self.first_party
                for alias in n.names:
                    name = (alias.asname or alias.name).split(".")[0]
                    scope.locals.add(name)
                    scope.imports[name] = first_party
                    if not first_party and n.module in {"requests", "httpx"}:
                        scope.http_methods[name] = alias.name
            elif isinstance(n, ast.ExceptHandler) and n.name:
                scope.locals.add(n.name)
            elif isinstance(n, ast.Lambda):
                args = n.args
                for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                    scope.locals.add(arg.arg)
        scope.locals -= scope.declared_global

    # ---- rule A: call sites

    def _match_calls(self, scope: _Scope) -> None:
        for node in scope.nodes:
            if not isinstance(node, ast.Call):
                continue
            match = self._match_endpoint(node, scope)
            if match is None:
                continue
            ref = match
            self.call_ref[node] = ref
            self.call_scope[node] = scope
            self.index.call_sites.append(
                CallSite(
                    file=self.file,
                    line=node.lineno,
                    col=node.col_offset,
                    api=ref.api,
                    endpoint_id=ref.endpoint_id,
                    method=ref.method,
                    span=self.span(node),
                    function=scope.function.name if scope.function is not None else None,
                )
            )

    def _match_endpoint(self, call: ast.Call, scope: _Scope) -> EndpointRef | None:
        func = call.func
        if isinstance(func, ast.Attribute):
            operation = func.attr
        elif isinstance(func, ast.Name):
            owner = scope.owner(func.id)
            operation = owner.http_methods.get(func.id) if owner else None
        else:
            return None
        positional = [a for a in call.args if not isinstance(a, ast.Starred)]
        if len(positional) != len(call.args):
            return None  # *args: cannot tell which argument is the URL
        keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
        if operation in _HTTP_METHODS:
            method = operation.upper()
            url = positional[0] if positional else keywords.get("url")
        elif operation == "request":
            method_node = positional[0] if positional else keywords.get("method")
            if not _is_str(method_node):
                return None
            method = method_node.value.upper()  # type: ignore[union-attr]
            url = positional[1] if len(positional) > 1 else keywords.get("url")
        else:
            return None
        if url is None:
            return None
        skeleton = self._skeleton(url).split("?", 1)[0].rstrip("/")
        best: _Template | None = None
        for template in self.templates:
            if template.ref.method != method or not template.pattern.search(skeleton):
                continue
            if best is None or template.literal_len > best.literal_len:
                best = template
        return best.ref if best is not None else None

    def _skeleton(self, node: ast.expr) -> str:
        """The URL with each unknown part as ``{}``: ``f"{BASE}/x/{i}"`` -> ``{}/x/{}``."""
        if _is_str(node):
            return node.value  # type: ignore[attr-defined]
        if isinstance(node, ast.JoinedStr):
            return "".join(
                part.value
                if isinstance(part, ast.Constant)
                else self._skeleton(part.value)  # FormattedValue
                for part in node.values
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._skeleton(node.left) + self._skeleton(node.right)
        if isinstance(node, ast.Name):
            return self.module_consts.get(node.id) or "{}"
        return "{}"

    # ---- rules B-D: bindings

    def _collect_bindings(self, scope: _Scope) -> None:
        for node in scope.nodes:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    self._bind(scope, target, node.value, "value")
                    self._note_list(scope, target, node.value)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self._bind(scope, node.target, node.value, "value")
                self._note_list(scope, node.target, node.value)
            elif isinstance(node, ast.NamedExpr):
                self._bind(scope, node.target, node.value, "value")
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                self._bind(scope, node.target, node.iter, "item")
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        self._bind(scope, item.optional_vars, item.context_expr, "value")
            elif isinstance(node, ast.AugAssign):
                if isinstance(node.op, ast.Add) and isinstance(node.target, ast.Name):
                    self._bind_existing(scope, node.target.id, node.value, "extend")  # lst += x
            elif isinstance(node, ast.Call):
                self._collect_call_bindings(scope, node)
            elif isinstance(node, ast.Return) and node.value is not None:
                scope.return_exprs.append((node.value, "return"))
            elif isinstance(node, ast.Yield) and node.value is not None:
                scope.return_exprs.append((node.value, "yield"))
            elif isinstance(node, ast.YieldFrom):
                scope.return_exprs.append((node.value, "yieldfrom"))

    def _collect_call_bindings(self, scope: _Scope, node: ast.Call) -> None:
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in ("extend", "append", "update")
            and isinstance(func.value, ast.Name)
            and len(node.args) == 1
            and not isinstance(node.args[0], ast.Starred)
        ):
            mode = "append" if func.attr == "append" else "extend"
            self._bind_existing(scope, func.value.id, node.args[0], mode)
        # key=lambda i: ..., map(lambda ...), filter(...), reduce(...): the callback's
        # parameters are elements of the iterable the callback is applied to.
        for callback in self._callbacks(node, scope):
            fn = callback.fn
            if isinstance(fn, ast.Lambda):
                self.hof_lambdas.add(fn)
                params = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
                for name, sources in zip(params, callback.params, strict=False):
                    for expr, mode in sources:
                        scope.binds.append((scope, name, expr, mode))
            elif self._module_function(fn, scope) is not None:
                self.fn_callbacks.append((scope, fn, callback))  # type: ignore[arg-type]

    def _callbacks(self, call: ast.Call, scope: _Scope) -> list[_Callback]:
        """The callbacks a builtin applies to the elements of an iterable, if ``call`` is one."""
        func = call.func
        args = [a for a in call.args if not isinstance(a, ast.Starred)]
        if len(args) != len(call.args):
            return []
        keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
        if isinstance(func, ast.Name):
            name = func.id
            if scope.owner(name) is not None and name not in ("reduce", "takewhile", "dropwhile"):
                return []  # a local name shadows the builtin
        elif isinstance(func, ast.Attribute):
            name = func.attr
        else:
            return []
        is_name = isinstance(func, ast.Name)
        if name == "sort" and not is_name and "key" in keywords:
            return [_Callback(keywords["key"], (((func.value, "item"),),))]  # type: ignore[union-attr]
        if name in ("sorted", "min", "max") and is_name and "key" in keywords and args:
            if name == "sorted" or len(args) == 1:
                return [_Callback(keywords["key"], (((args[0], "item"),),))]
            return [_Callback(keywords["key"], (tuple((a, "value") for a in args),))]
        if name == "filter" and is_name and len(args) == 2:
            return [_Callback(args[0], (((args[1], "item"),),))]
        if name == "map" and is_name and len(args) >= 2:
            return [_Callback(args[0], tuple(((a, "item"),) for a in args[1:]))]
        if name == "reduce" and len(args) >= 2:
            start = ((args[2], "value"),) if len(args) >= 3 else ()
            return [_Callback(args[0], (start, ((args[1], "item"),)))]
        if name in ("takewhile", "dropwhile") and len(args) == 2:
            return [_Callback(args[0], (((args[1], "item"),),))]
        return []

    def _bind(self, scope: _Scope, target: ast.expr, expr: ast.expr, mode: str) -> None:
        if isinstance(target, ast.Name):
            if target.id in scope.declared_global:
                scope.stores.append((expr, mode, None))  # a global: reads through it are lost
            else:
                scope.binds.append((scope, target.id, expr, mode))
        elif isinstance(target, (ast.Tuple, ast.List)):
            plan = self._unpack_plan(target, expr, mode)
            if plan is not None:
                for name_node, source, how in plan:
                    self._bind(scope, name_node, source, how)
                return
            # Unpacking something we cannot take apart: each name may hold a part of a list or
            # of a sequence of pairs, but a tracked JSON value unpacked this way is lost.
            for element in target.elts:
                if isinstance(element, ast.Name):
                    self._bind(scope, element, expr, "unpack_item" if mode == "item" else "unpack")
            scope.stores.append((expr, mode, frozenset({"tracked", "resp"})))
        elif isinstance(target, (ast.Starred, ast.Attribute, ast.Subscript)):
            scope.stores.append((expr, mode, None))

    @staticmethod
    def _unpack_plan(
        target: ast.Tuple | ast.List, expr: ast.expr, mode: str
    ) -> list[tuple[ast.Name, ast.expr, str]] | None:
        """Bind the names of ``for i, x in enumerate(xs)`` (and zip, .items()) one by one."""
        if mode != "item" or not isinstance(expr, ast.Call):
            return None
        elts = target.elts
        func = expr.func
        args = expr.args
        if any(isinstance(a, ast.Starred) for a in args):
            return None
        if isinstance(func, ast.Name) and func.id == "enumerate" and args and len(elts) == 2:
            if isinstance(elts[1], ast.Name):
                return [(elts[1], args[0], "item")]
        if isinstance(func, ast.Name) and func.id == "zip" and args and len(elts) == len(args):
            if all(isinstance(e, ast.Name) for e in elts):
                return [(e, a, "item") for e, a in zip(elts, args, strict=False)]  # type: ignore[misc]
        if isinstance(func, ast.Attribute) and func.attr == "items" and not args:
            if len(elts) == 2 and isinstance(elts[1], ast.Name):
                return [(elts[1], func.value, "mapvalue")]
        return None

    def _bind_existing(self, scope: _Scope, name: str, expr: ast.expr, mode: str) -> None:
        """``lst.extend(x)`` / ``lst += x`` / ``lst.append(x)``: bind the name where it lives."""
        owner = scope.owner(name)
        if owner is not None:
            scope.binds.append((owner, name, expr, mode))

    @staticmethod
    def _note_list(scope: _Scope, target: ast.expr, value: ast.expr) -> None:
        """Remember names assigned a list: ``lst += x`` on one of them iterates ``x``."""
        is_list = isinstance(value, (ast.List, ast.ListComp)) or (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "list"
        )
        if is_list and isinstance(target, ast.Name):
            scope.list_names.add(target.id)

    # ---- the fixed point (rule E)

    def _index_functions(self) -> None:
        """Top-level functions (defined once, not rebound) that calls by name can be traced into."""
        module = self.scopes[0]
        seen: dict[str, int] = {}
        for node in module.nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                seen[node.name] = seen.get(node.name, 0) + 1
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                seen[node.id] = seen.get(node.id, 0) + 1
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    name = (alias.asname or alias.name).split(".")[0]
                    seen[name] = seen.get(name, 0) + 1
        for scope in self.scopes[1:]:
            node = scope.node
            if (
                scope.parent is module
                and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and seen.get(node.name) == 1
            ):
                self.functions[node.name] = scope

    def _solve_all(self) -> None:
        """Solve every scope, then bind call arguments to parameters; repeat to a fixed point."""
        for _ in range(_MAX_FLOW_ROUNDS):
            changed = False
            for scope in self.scopes:
                changed |= self._solve(scope)
            changed |= self._propagate_calls()
            if not changed:
                break
        else:
            for scope in self.scopes:  # make the last round's bindings visible
                self._solve(scope)
        for scope in self.scopes:
            scope.frozen = True
            scope.cache.clear()

    def _solve(self, scope: _Scope) -> bool:
        """Grow ``scope``'s bindings and returns; True if anything new was learned."""
        grew = False
        for _ in range(_MAX_ROUNDS):
            changed = False
            for owner, name, expr, mode in scope.binds:
                values = self._bound_values(self._eval(expr, scope), mode)
                known = owner.env.setdefault(name, set())
                fresh = {v for v in values if v not in known and _short(v)}
                if fresh:
                    known |= fresh
                    changed = grew = True
            for expr, how in scope.return_exprs:
                values = self._returned(expr, how, scope)
                fresh = {v for v in values if v not in scope.returns and _short(v)}
                if fresh:
                    scope.returns |= fresh
                    changed = grew = True
            if not changed:
                break
        return grew

    def _bound_values(self, values: frozenset[_Val], mode: str) -> frozenset[_Val]:
        """What a name receives from ``values``, by how it is bound."""
        if mode == "item":  # for x in values
            return self._elements(values)
        if mode == "append":  # lst.append(values)
            return self._as_list(values)
        if mode == "extend":  # lst.extend(values), lst += values, d.update(values)
            return frozenset(v for v in values if v.kind in ("tracked", "list", "map"))
        if mode == "unpack":  # a, b = values
            return self._items_of(values, "list")
        if mode == "unpack_item":  # for a, b in values
            return self._items_of(values, "pairs")
        if mode == "mapvalue":  # for k, v in values.items()
            return self._items_of(values, "map")
        return values

    @staticmethod
    def _items_of(values: Iterable[_Val], kind: str) -> frozenset[_Val]:
        return frozenset(
            _Val("tracked", v.api, v.endpoint_id, v.path) for v in values if v.kind == kind
        )

    @staticmethod
    def _as_list(values: Iterable[_Val]) -> frozenset[_Val]:
        """A list holding each tracked value; lists inside lists cannot be represented."""
        return frozenset(
            _Val("list", v.api, v.endpoint_id, v.path) for v in values if v.kind == "tracked"
        )

    def _returned(self, expr: ast.expr, how: str, scope: _Scope) -> frozenset[_Val]:
        values = self._eval(expr, scope)
        return self._as_list(values) if how == "yield" else values

    def _module_function(self, node: ast.AST, scope: _Scope) -> _Scope | None:
        """The top-level function of this module that the name ``node`` refers to, if any."""
        if not isinstance(node, ast.Name) or node.id not in self.functions:
            return None
        return self.functions[node.id] if scope.owner(node.id) is self.scopes[0] else None

    def _called_function(self, call: ast.Call, scope: _Scope) -> _Scope | None:
        """The top-level function of this module that ``call`` calls by name, if any."""
        return self._module_function(call.func, scope)

    @staticmethod
    def _call_arguments(call: ast.Call, target: _Scope) -> Iterator[tuple[str | None, ast.expr]]:
        """(parameter the argument binds, or None if it binds none, argument expression)."""
        for i, arg in enumerate(call.args):
            if isinstance(arg, ast.Starred):
                yield None, arg.value
            else:
                yield (target.positional[i] if i < len(target.positional) else None), arg
        for kw in call.keywords:
            if kw.arg is not None and kw.arg in target.keyword:
                yield kw.arg, kw.value
            else:
                yield None, kw.value

    def _propagate_calls(self) -> bool:
        """Bind call arguments, and callback arguments, to the parameters they reach."""
        changed = False

        def bind(target: _Scope, param: str, values: Iterable[_Val]) -> None:
            nonlocal changed
            known = target.env.setdefault(param, set())
            fresh = {v for v in values if v not in known and _short(v)}
            if fresh:
                known |= fresh
                changed = True

        for scope in self.scopes:
            for node in scope.nodes:
                if not isinstance(node, ast.Call):
                    continue
                target = self._called_function(node, scope)
                if target is None:
                    continue
                for param, arg in self._call_arguments(node, target):
                    if param is not None:
                        bind(target, param, self._eval(arg, scope))
        for scope, fn, callback in self.fn_callbacks:
            target = self._module_function(fn, scope)
            if target is None:
                continue
            for index, sources in enumerate(callback.params):
                if index >= len(target.positional):
                    continue
                for expr, mode in sources:
                    values = self._eval(expr, scope)
                    bind(target, target.positional[index], self._bound_values(values, mode))
        return changed

    def _elements(self, values: Iterable[_Val]) -> frozenset[_Val]:
        """What iterating over ``values`` yields."""
        out = set()
        for v in values:
            if v.kind == "tracked":
                out.add(_Val("tracked", v.api, v.endpoint_id, child_item(v.path)))  # type: ignore[arg-type]
            elif v.kind == "list":
                out.add(_Val("tracked", v.api, v.endpoint_id, v.path))
            elif v.kind == "pairs":
                out.add(_Val("list", v.api, v.endpoint_id, v.path))  # each pair is a tuple
        return frozenset(out)

    def _eval(self, node: ast.AST, scope: _Scope) -> frozenset[_Val]:
        """The responses / tracked JSON values an expression can evaluate to."""
        if scope.frozen and node in scope.cache:
            return scope.cache[node]
        result = self._eval_uncached(node, scope)
        if scope.frozen:
            scope.cache[node] = result
        return result

    def _eval_uncached(self, node: ast.AST, scope: _Scope) -> frozenset[_Val]:
        if isinstance(node, (ast.Await, ast.NamedExpr)):
            return self._eval(node.value, scope)
        if isinstance(node, ast.IfExp):
            return self._eval(node.body, scope) | self._eval(node.orelse, scope)
        if isinstance(node, ast.BoolOp):
            return frozenset().union(*(self._eval(v, scope) for v in node.values))
        if isinstance(node, ast.Name):
            owner = scope.owner(node.id)
            return frozenset(owner.env.get(node.id, ())) if owner is not None else frozenset()
        if isinstance(node, ast.Subscript):
            return self._eval_subscript(node, scope)
        if isinstance(node, ast.Call):
            return self._eval_call(node, scope)
        if isinstance(node, ast.Attribute):
            if node.attr in ("text", "content"):  # resp.text / resp.content
                return self._raw(self._eval(node.value, scope))
            return frozenset()
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            out: set[_Val] = set()
            for element in node.elts:
                if isinstance(element, ast.Starred):  # [*xs]
                    out |= self._as_list(self._elements(self._eval(element.value, scope)))
                else:
                    out |= self._as_list(self._eval(element, scope))
            return frozenset(out)
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return self._as_list(self._eval(node.elt, scope))
        if isinstance(node, ast.DictComp):
            return self._as_map(self._eval(node.value, scope))
        if isinstance(node, ast.Dict):
            out = set()
            for key, value in zip(node.keys, node.values, strict=False):
                values = self._eval(value, scope)
                if key is None:  # {**xs}: a copy
                    out |= {v for v in values if v.kind in ("tracked", "map")}
                else:
                    out |= self._as_map(values)
            return frozenset(out)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self._eval(node.left, scope), self._eval(node.right, scope)
            if all(side and all(v.kind == "list" for v in side) for side in (left, right)):
                return left | right  # one list plus another
        return frozenset()

    @staticmethod
    def _as_map(values: Iterable[_Val]) -> frozenset[_Val]:
        return frozenset(
            _Val("map", v.api, v.endpoint_id, v.path) for v in values if v.kind == "tracked"
        )

    @staticmethod
    def _raw(values: Iterable[_Val]) -> frozenset[_Val]:
        return frozenset(
            _Val("raw", v.api, v.endpoint_id, None) for v in values if v.kind == "resp"
        )

    def _eval_subscript(self, node: ast.Subscript, scope: _Scope) -> frozenset[_Val]:
        base = self._eval(node.value, scope)
        if isinstance(node.slice, ast.Slice):
            # a slice of a list is a list of the same elements; a slice of a tracked JSON value
            # is reported by the read emitter (dynamic_key)
            return frozenset(v for v in base if v.kind in ("list", "pairs"))
        return self._child(base, _constant_key(node.slice))

    def _eval_call(self, node: ast.Call, scope: _Scope) -> frozenset[_Val]:
        ref = self.call_ref.get(node)
        if ref is not None:
            return frozenset({_Val("resp", ref.api, ref.endpoint_id, None)})
        target = self._called_function(node, scope)
        if target is not None:
            return frozenset(target.returns)
        func = node.func
        args = [a for a in node.args if not isinstance(a, ast.Starred)]
        if isinstance(func, ast.Name):
            if scope.owner(func.id) is not None:
                return frozenset()  # a local name shadows the builtin
            return self._eval_builtin(func.id, node, args, scope)
        if not isinstance(func, ast.Attribute):
            return frozenset()
        attr = func.attr
        base = self._eval(func.value, scope)
        if attr == "json" and not args:
            return frozenset(
                _Val("tracked", v.api, v.endpoint_id, ROOT) for v in base if v.kind == "resp"
            )
        if attr == "raise_for_status":
            return frozenset(v for v in base if v.kind == "resp")
        if attr == "read" and not args:
            return self._raw(base)
        if attr in ("loads", "load") and args:  # json.loads(resp.text)
            return frozenset(
                _Val("tracked", v.api, v.endpoint_id, ROOT)
                for v in self._eval(args[0], scope)
                if v.kind == "raw"
            )
        if attr == "pop" and not args:  # rows.pop(): the last element of a JSON array or a list
            elements = frozenset(
                _Val("tracked", v.api, v.endpoint_id, child_item(v.path))  # type: ignore[arg-type]
                for v in base
                if v.kind == "tracked"
            )
            return elements | self._child([v for v in base if v.kind in ("list", "map")], None)
        if attr in ("get", "pop", "setdefault"):
            return self._child(base, _constant_key(args[0]) if args else None)
        if attr == "copy" and not args:
            return frozenset(v for v in base if v.kind in ("tracked", "list", "map", "pairs"))
        if attr in ("copy", "deepcopy") and args and _is_name(func.value, "copy"):
            kinds = _NESTED | {"tracked"}
            return frozenset(v for v in self._eval(args[0], scope) if v.kind in kinds)
        if attr == "values" and not args:
            return self._as_list(self._items_of(base, "map"))
        if attr == "items" and not args:
            return frozenset(
                _Val("pairs", v.api, v.endpoint_id, v.path) for v in base if v.kind == "map"
            )
        if attr in ("takewhile", "dropwhile") and len(args) == 2:
            return frozenset(v for v in self._eval(args[1], scope) if v.kind in _SEQUENCES)
        return frozenset()

    def _eval_builtin(
        self, name: str, node: ast.Call, args: list[ast.expr], scope: _Scope
    ) -> frozenset[_Val]:
        if name in ("list", "tuple", "set", "frozenset", "sorted", "reversed", "iter") and args:
            return frozenset(v for v in self._eval(args[0], scope) if v.kind in _SEQUENCES)
        if name in ("enumerate", "zip") and args:
            items: set[_Val] = set()
            for arg in args:
                items |= self._elements(self._eval(arg, scope))
            return frozenset(
                _Val("pairs", v.api, v.endpoint_id, v.path) for v in items if v.kind == "tracked"
            )
        if name == "filter" and len(args) == 2:
            return frozenset(v for v in self._eval(args[1], scope) if v.kind in _SEQUENCES)
        if name in ("min", "max") and args:
            if len(args) == 1:
                return self._elements(self._eval(args[0], scope))
            return frozenset().union(*(self._eval(a, scope) for a in args))
        if name == "next" and args:
            found = self._elements(self._eval(args[0], scope))
            return found | (self._eval(args[1], scope) if len(args) > 1 else frozenset())
        if name == "map" and len(args) >= 2:
            fn = args[0]
            if isinstance(fn, ast.Lambda):
                return self._as_list(self._eval(fn.body, scope))
            function = self._module_function(fn, scope)
            return self._as_list(function.returns) if function is not None else frozenset()
        if name == "dict":
            out: set[_Val] = set()
            if args:
                for v in self._eval(args[0], scope):
                    if v.kind in ("tracked", "map"):
                        out.add(v)  # dict(x) is a copy
                    elif v.kind in ("list", "pairs"):
                        out.add(_Val("map", v.api, v.endpoint_id, v.path))
            for kw in node.keywords:
                out |= self._as_map(self._eval(kw.value, scope))
            return frozenset(out)
        return frozenset()

    @staticmethod
    def _child(values: Iterable[_Val], key: tuple[str, str | int] | None) -> frozenset[_Val]:
        """``value[key]`` / ``value.get(key)``; ``key`` None means a key that is not constant."""
        out = set()
        for v in values:
            if v.kind == "tracked":
                if key is None:
                    continue  # reported by the read emitter (dynamic_key)
                kind, value = key
                path = child_key(v.path, value) if kind == "str" else child_item(v.path)  # type: ignore[arg-type]
                out.add(_Val("tracked", v.api, v.endpoint_id, path))
            elif v.kind in ("list", "map"):  # any index or key: an element / a value
                out.add(_Val("tracked", v.api, v.endpoint_id, v.path))
            elif v.kind == "pairs":  # pairs[i] is a tuple
                out.add(_Val("list", v.api, v.endpoint_id, v.path))
        return frozenset(out)

    # ---- emitting reads

    def _emit_reads(self, scope: _Scope) -> None:
        function_span = self.span(scope.function) if scope.function is not None else None
        containers = (ast.List, ast.Tuple, ast.Set, ast.ListComp, ast.SetComp)
        containers += (ast.GeneratorExp, ast.DictComp, ast.Dict)
        for node in scope.nodes:
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                self._emit_subscript(node, scope, function_span)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                parent = self.parent.get(node)
                if isinstance(parent, (ast.Subscript, ast.Attribute)) and parent.value is node:
                    continue  # the child read stands for this use
                for val in self._tracked(self._eval(node, scope)):
                    self._add_read(node, val, val.path, "none", None, None, function_span)
            elif isinstance(node, ast.Call):
                self._emit_call_reads(node, scope, function_span)
            elif isinstance(node, ast.Lambda) and node not in self.hof_lambdas:
                # a lambda used as a value: whatever it returns leaves the scanner's sight
                self._flag(node.body, scope, function_span, kinds=_CARRIERS)
            elif isinstance(node, containers):
                if not isinstance(getattr(node, "ctx", None), ast.Store):
                    for expr in self._contained(node):  # lists and dicts inside lists and dicts
                        self._flag(expr, scope, function_span, kinds=_NESTED)
        for expr, mode, kinds in scope.stores:
            values = self._eval(expr, scope)
            if mode == "item":
                values = self._elements(values)
            for val in sorted(values):
                if kinds is None or val.kind in kinds:
                    self._unresolved(expr, val, "none", "unsupported_construct", function_span)
        if isinstance(scope.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if scope not in self.functions.values():
                # A method, a nested function, an ambiguous name: its callers cannot be traced.
                for expr, how in scope.return_exprs:
                    for val in sorted(self._returned(expr, how, scope)):
                        self._unresolved(expr, val, "none", "unsupported_construct", function_span)

    def _flag(self, expr: ast.expr, scope: _Scope, function_span, *, kinds) -> None:
        """Record an unresolved read for each value of ``expr`` of one of ``kinds``."""
        for val in sorted(self._eval(expr, scope)):
            if val.kind in kinds:
                self._unresolved(expr, val, "none", "unsupported_construct", function_span)

    @staticmethod
    def _contained(node: ast.AST) -> list[ast.expr]:
        """The expressions whose values a list, set, dict or comprehension holds."""
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return [e for e in node.elts if not isinstance(e, ast.Starred)]
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return [node.elt]
        if isinstance(node, ast.DictComp):
            return [node.value]
        assert isinstance(node, ast.Dict)
        return [v for k, v in zip(node.keys, node.values, strict=False) if k is not None]

    def _emit_subscript(self, node: ast.Subscript, scope: _Scope, function_span) -> None:
        key = _constant_key(node.slice)
        is_slice = isinstance(node.slice, ast.Slice)
        for val in sorted(self._eval(node.value, scope)):
            if val.kind in ("list", "map"):
                if not is_slice:  # out[0], d["k"]: a use of the element; its key is not the API's
                    self._add_read(node, val, val.path, "subscript", None, None, function_span)
            elif val.kind != "tracked":
                continue
            elif key is None:
                self._unresolved(node, val, "subscript", "dynamic_key", function_span)
            else:
                key_span = self.span(node.slice) if key[0] == "str" else None
                self._read(node, val, key, "subscript", key_span, function_span)

    def _emit_call_reads(self, node: ast.Call, scope: _Scope, function_span) -> None:
        """Reads made by a call: ``.get``, dict views, and hand-offs the scanner cannot follow."""
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("get", "pop", "setdefault"):
            self._emit_lookup(node, func, scope, function_span)
        if isinstance(func, ast.Attribute) and func.attr in _DICT_VIEWS:
            for val in self._tracked(self._eval(func.value, scope)):
                self._unresolved(node, val, "none", "unsupported_construct", function_span)
        if isinstance(func, ast.Attribute) and func.attr == "append" and len(node.args) == 1:
            self._flag(node.args[0], scope, function_span, kinds=_NESTED)  # a list in a list
        self._emit_callback_handoffs(node, scope, function_span)
        if node in self.call_ref:
            return
        target = self._called_function(node, scope)
        if target is not None:
            # An argument that binds no named parameter (*args, **kwargs, surplus) is lost.
            lost = [arg for param, arg in self._call_arguments(node, target) if param is None]
            reason = "unsupported_construct"
        else:
            lost = [arg for _, arg in self._call_arguments(node, _NO_PARAMS)]
            reason = self._opaque_func(func, scope)
            if reason is None and self._is_rearranger(func, scope):
                reason = "unsupported_construct"
            if reason is None:
                return
        for arg in lost:
            for val in sorted(self._eval(arg, scope)):
                self._unresolved(arg, val, "none", reason, function_span)

    def _emit_lookup(
        self, node: ast.Call, func: ast.Attribute, scope: _Scope, function_span
    ) -> None:
        """``x.get(k)``, ``x.pop(k)``, ``x.setdefault(k, d)``: a read of a child or an element."""
        first = node.args[0] if node.args else None
        for val in sorted(self._eval(func.value, scope)):
            if val.kind in ("list", "map"):
                if node.args or func.attr == "pop":
                    self._add_read(node, val, val.path, "get", None, None, function_span)
            elif val.kind == "tracked":
                if first is None and func.attr == "pop":  # rows.pop(): one element of the array
                    path = child_item(val.path)  # type: ignore[arg-type]
                    self._add_read(node, val, path, "get", None, None, function_span)
                    continue
                if first is None and func.attr != "get":
                    continue  # setdefault() without a key is not valid Python
                key = _constant_key(first) if first is not None else None
                if key is None:
                    self._unresolved(node, val, "get", "dynamic_key", function_span)
                else:
                    key_span = self.span(first) if key[0] == "str" else None
                    self._read(node, val, key, "get", key_span, function_span)

    def _emit_callback_handoffs(self, node: ast.Call, scope: _Scope, function_span) -> None:
        """``map(helpers.fix, rows)``: rows reach a callable that is not this module's."""
        for callback in self._callbacks(node, scope):
            fn = callback.fn
            if isinstance(fn, ast.Lambda) or self._module_function(fn, scope) is not None:
                continue
            reason = self._opaque_func(fn, scope)
            if reason is None:
                continue
            for sources in callback.params:
                for expr, mode in sources:
                    values = self._eval(expr, scope)
                    if mode == "item":
                        values = self._elements(values)
                    for val in sorted(values):
                        self._unresolved(expr, val, "none", reason, function_span)

    def _is_rearranger(self, func: ast.expr, scope: _Scope) -> bool:
        if isinstance(func, ast.Name):
            return func.id in _REARRANGERS and scope.owner(func.id) in (None, self.scopes[0])
        return isinstance(func, ast.Attribute) and func.attr in _REARRANGERS

    def _opaque_callee(self, call: ast.Call, scope: _Scope) -> str | None:
        return self._opaque_func(call.func, scope)

    def _opaque_func(self, func: ast.expr, scope: _Scope) -> str | None:
        """Why a call's arguments cannot be followed into the callee, or None if they need not.

        Imported from a first-party module: ``passed_out_of_module``. A class defined here or a
        method of the enclosing class: ``unsupported_construct`` (classes are not followed).
        Standard-library and third-party callables are not followed either, but they cannot
        change how this project reads the response, so they stay ordinary ``passed`` reads.
        """
        root = func
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name):
            owner = scope.owner(root.id)
            if owner is not None:
                if owner.imports.get(root.id):
                    return "passed_out_of_module"
                if root.id in owner.class_names:
                    return "unsupported_construct"
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in ("self", "cls")
        ):
            outer: _Scope | None = scope
            while outer is not None and not (outer.parent is not None and outer.parent.is_class):
                outer = outer.parent
            if outer is not None and func.attr in outer.parent.method_names:  # type: ignore[union-attr]
                return "unsupported_construct"
        return None

    @staticmethod
    def _tracked(values: Iterable[_Val]) -> list[_Val]:
        return sorted(v for v in values if v.kind == "tracked")

    def _read(self, node, val, key, access, key_span, function_span) -> None:
        kind, value = key
        path = child_key(val.path, value) if kind == "str" else child_item(val.path)  # type: ignore[arg-type]
        if len(path) <= _MAX_PATH_LEN:
            self._add_read(node, val, path, access, key_span, None, function_span)

    def _unresolved(self, node, val, access, reason, function_span) -> None:
        self._add_read(node, val, None, access, None, reason, function_span, lost_path=val.path)

    def _add_read(
        self, node, val, path, access, key_span, reason, function_span, *, lost_path=None
    ) -> None:
        expr_span = self.span(node)
        marker = (expr_span, val.api, val.endpoint_id, path, access, reason, lost_path)
        if marker in self.seen_reads:
            return
        self.seen_reads.add(marker)
        self.index.reads.append(
            FieldRead(
                file=self.file,
                line=node.lineno,
                col=node.col_offset,
                api=val.api,
                endpoint_id=val.endpoint_id,
                path=path,
                access=access,
                context=self._context(node),
                key_span=key_span,
                expr_span=expr_span,
                function_span=function_span,
                reason=reason,
                lost_path=lost_path,
            )
        )

    # ---- rule F: the context of a read

    def _context(self, e: ast.AST) -> Context:  # noqa: C901 - one branch per row of the table
        p = self.parent.get(e)
        if p is None:
            return "other"
        # a read that is itself read deeper (subscript, .get, method call, attribute)
        if isinstance(p, (ast.Subscript, ast.Attribute)) and p.value is e:
            return "other"
        if isinstance(p, ast.BinOp):
            other = p.right if p.left is e else p.left
            if isinstance(p.op, ast.Mod) and p.right is e and _is_str_literal(p.left):
                return "format"  # "..." % x
            if isinstance(p.op, ast.Add):
                if _is_str_literal(other):
                    return "concat_str"
                return "arithmetic" if _is_number(other) else "add_unknown"
            if isinstance(p.op, (ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)):
                return "arithmetic"
            return "other"
        if isinstance(p, ast.AugAssign) and p.value is e:
            if not isinstance(p.op, ast.Add):
                return "arithmetic"
            if isinstance(p.target, ast.Name) and self._is_list_name(p.target.id):
                return "iterate"  # lst += x
            return "add_unknown"
        if isinstance(p, ast.FormattedValue):
            return "format"
        call = self._argument_of(e, p)
        if call is not None:
            return self._call_argument_context(call)
        if isinstance(p, ast.Compare):
            return "compare"
        if isinstance(p, (ast.For, ast.AsyncFor, ast.comprehension)) and p.iter is e:
            return "iterate"
        if (
            (isinstance(p, (ast.If, ast.While, ast.IfExp)) and p.test is e)
            or (isinstance(p, ast.UnaryOp) and isinstance(p.op, ast.Not))
            or isinstance(p, ast.BoolOp)
            or (isinstance(p, ast.comprehension) and any(i is e for i in p.ifs))
        ):
            return "bool_test"
        if isinstance(p, ast.Tuple):
            outer = self.parent.get(p)
            if (
                isinstance(outer, ast.BinOp)
                and isinstance(outer.op, ast.Mod)
                and outer.right is p
                and _is_str_literal(outer.left)
            ):
                return "format"  # "%s-%s" % (a, b)
        if (
            (isinstance(p, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.Return)) and p.value is e)
            or isinstance(p, (ast.List, ast.Tuple, ast.Set))
            or (isinstance(p, ast.Dict) and any(x is e for x in (*p.keys, *p.values)))
            or (isinstance(p, ast.Subscript) and p.slice is e)
        ):
            return "stored"
        return "other"

    def _is_list_name(self, name: str) -> bool:
        owner = self.current.owner(name) if self.current is not None else None
        return owner is not None and name in owner.list_names

    def _argument_of(self, e: ast.AST, parent: ast.AST) -> ast.Call | None:
        """The call that ``e`` is an argument of (positional, keyword or starred), if any."""
        node: ast.AST = parent
        if isinstance(node, (ast.keyword, ast.Starred)):
            node = self.parent.get(node, node)
        if isinstance(node, ast.Call) and node.func is not e:
            return node
        return None

    @staticmethod
    def _call_argument_context(call: ast.Call) -> Context:
        func = call.func
        name = func.id if isinstance(func, ast.Name) else None
        if name == "str":
            return "format"
        if isinstance(func, ast.Attribute):
            if func.attr == "format" and _is_str_literal(func.value):
                return "format"
            if func.attr == "extend":
                return "iterate"
            if func.attr == "Decimal":
                return "numeric_cast"
        if name in _NUMERIC_CASTS:
            return "numeric_cast"
        return "passed"

    # ---- rule G: auth sites

    def _emit_auth_sites(self) -> None:
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            ref = self.call_ref.get(node)
            constructor = _is_httpx_client(node.func)
            if ref is None and not constructor:
                continue
            apis = [ref.api] if ref is not None else sorted(self.auth_keys)
            for kw in node.keywords:
                if kw.arg not in ("params", "headers"):
                    continue
                kwarg: Literal["params", "headers"] = kw.arg  # type: ignore[assignment]
                value = kw.value
                if not isinstance(value, ast.Dict):
                    if ref is not None:
                        self._auth_site(node, ref.api, kwarg, "", False)
                    continue
                if ref is not None and any(k is None for k in value.keys):
                    self._auth_site(node, ref.api, kwarg, "", False)  # **unpacked: unknown keys
                for key_node in value.keys:
                    if not _is_str(key_node):
                        continue
                    key = key_node.value  # type: ignore[union-attr]
                    for api in apis:
                        if _auth_key_matches(key, kwarg, self.auth_keys.get(api, ())):
                            self._auth_site(node, api, kwarg, key, True)

    def _auth_site(self, call: ast.Call, api: str, kwarg, key: str, literal: bool) -> None:
        self.index.auth_sites.append(
            AuthSite(
                file=self.file,
                line=call.lineno,
                api=api,
                call_span=self.span(call),
                kwarg=kwarg,
                key=key,
                literal=literal,
            )
        )

    # ---- rule H: pagination sites

    def _emit_pagination_sites(self) -> None:
        top_level = {f"$.{name}": name for name in _RESPONSE_FIELDS}
        for call, ref in self.call_ref.items():
            for loop in self._enclosing_loops(call):
                span = self.span(loop)
                request_param = _pagination_param(call)
                fields = sorted(
                    (
                        r
                        for r in self.index.reads_for(ref.api, ref.endpoint_id)
                        if r.path in top_level
                        and span.start <= r.expr_span.start
                        and r.expr_span.end <= span.end
                    ),
                    key=lambda r: (r.expr_span.start, r.expr_span.end),
                )
                response_field = fields[0].path if fields else None
                if request_param is None and response_field is None:
                    continue
                self.index.pagination_sites.append(
                    PaginationSite(
                        file=self.file,
                        line=loop.lineno,
                        api=ref.api,
                        endpoint_id=ref.endpoint_id,
                        loop_span=span,
                        request_param=request_param,
                        response_field=response_field,
                    )
                )
                break  # the innermost loop with evidence is the pagination loop

    def _enclosing_loops(self, call: ast.Call) -> Iterator[ast.AST]:
        """Loops whose repeated part contains ``call``, innermost first (same function only)."""
        child: ast.AST = call
        node = self.parent.get(child)
        while node is not None and not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.Module)
        ):
            if isinstance(node, (ast.For, ast.AsyncFor)):
                if child is not node.iter and child is not node.target:
                    yield node
            elif isinstance(node, ast.While):
                yield node
            child, node = node, self.parent.get(node)


# --------------------------------------------------------------------------- helpers

# A callee that binds no parameters: every argument handed to it counts as lost.
_NO_PARAMS = _Scope(ast.Module(body=[], type_ignores=[]), None)


def _scope_body(node: ast.AST) -> list[ast.AST]:
    return list(getattr(node, "body", []))


def _header_exprs(node: ast.AST) -> list[ast.AST]:
    """Decorators, defaults and bases of a def/class: they run in the enclosing scope."""
    out: list[ast.AST] = list(node.decorator_list)  # type: ignore[attr-defined]
    if isinstance(node, ast.ClassDef):
        out.extend(node.bases)
        out.extend(kw.value for kw in node.keywords)
    else:
        out.extend(node.args.defaults)  # type: ignore[attr-defined]
        out.extend(d for d in node.args.kw_defaults if d is not None)  # type: ignore[attr-defined]
    return out


def line_starts(source: bytes) -> list[int]:
    """Byte offset where each line of ``source`` starts (see ``_line_starts``)."""
    return _line_starts(source)


def _line_starts(source: bytes) -> list[int]:
    """Byte offset where each line starts (Python's tokenizer ends lines at \\n, \\r\\n or \\r)."""
    first = 3 if source.startswith(b"\xef\xbb\xbf") else 0  # AST columns exclude the BOM
    starts = [first]
    starts.extend(m.end() for m in re.finditer(rb"\r\n|\r|\n", source))
    return starts


def _compile_template(ref: EndpointRef) -> _Template:
    path = ref.path.split("?", 1)[0]
    if len(path) > 1:
        path = path.rstrip("/")
    parts = re.split(r"\{[^{}]*\}", path)
    # A `{}` in the template matches exactly one non-empty segment; the skeleton's own `{}`
    # (an unknown value) is such a segment. The match is anchored at the end only, so a base
    # URL or prefix in front is absorbed.
    pattern = "[^/]+".join(re.escape(part) for part in parts) + "$"
    return _Template(ref, re.compile(pattern), sum(len(part) for part in parts))


def _is_name(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _is_str(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_str_literal(node: ast.AST) -> bool:
    return _is_str(node) or isinstance(node, ast.JoinedStr)


def _is_number(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and not isinstance(node.value, bool)
    )


def _constant_key(node: ast.AST | None) -> tuple[str, str | int] | None:
    """("str", key) or ("int", index) for a constant subscript / ``.get`` key, else None."""
    if _is_str(node):
        return ("str", node.value)  # type: ignore[union-attr]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node = node.operand
    if _is_number(node) and isinstance(node.value, int):  # type: ignore[union-attr]
        return ("int", node.value)  # type: ignore[union-attr]
    return None


def _short(val: _Val) -> bool:
    return val.path is None or len(val.path) <= _MAX_PATH_LEN


def _is_httpx_client(func: ast.expr) -> bool:
    return (
        isinstance(func, ast.Attribute)
        and func.attr in ("Client", "AsyncClient")
        and isinstance(func.value, ast.Name)
        and func.value.id == "httpx"
    )


def _auth_key_matches(key: str, kwarg: str, names: Iterable[str]) -> bool:
    if kwarg == "headers":  # header names are case-insensitive
        return key.lower() in {n.lower() for n in names}
    return key in names


def _pagination_param(call: ast.Call) -> str | None:
    for kw in call.keywords:
        if kw.arg == "params" and isinstance(kw.value, ast.Dict):
            for key in kw.value.keys:
                if _is_str(key) and key.value in _REQUEST_PARAMS:  # type: ignore[union-attr]
                    return key.value  # type: ignore[union-attr]
    return None
