"""Conservative, offline discovery of Python HTTP calls. Never import project code."""

import ast
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from driftpilot.config import ConfigError, DriftConfig
from driftpilot.contract import ContractStore

METHODS = {"get", "head", "put", "delete", "patch", "post"}
SKIP = {"venv", "env", "node_modules", "build", "dist", "__pycache__", "tests"}


@dataclass(frozen=True)
class Call:
    file: str
    line: int
    method: str
    origin: str
    path: str


@dataclass
class Discovery:
    calls: list[Call] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _target(raw: str, base: str) -> tuple[str, str] | None:
    if raw.startswith("/") and not raw.startswith("//") and base:
        raw = base.rstrip("/") + raw
    try:
        url = urlsplit(raw)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or "\\" in raw
            or url.port == 0
        ):
            return None
    except ValueError:
        return None
    path = url.path or "/"
    # Avoid interpolating config variables or retaining opaque identifiers in a draft.
    if not re.fullmatch(r"[\w.:\[\]-]+", url.netloc) or not re.fullmatch(r"[/\w.-]+", path):
        return None
    if any(part in {".", ".."} or len(part) >= 24 or part.isdigit() for part in path.split("/")):
        return None
    if re.search(r"/(?:api[_-]?key|token|secret|password|auth|webhooks?)/", path, re.I):
        return None
    return f"{url.scheme}://{url.netloc.lower()}", path


class _Calls(ast.NodeVisitor):
    def __init__(self, name: str, report: Discovery):
        self.name = name
        self.report = report
        self.names = {}
        self.clients = {}
        self.constants = {}

    def literal_url(self, expr):
        if isinstance(expr, ast.Name):
            return self.constants.get(expr.id, "")
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left, right = self.literal_url(expr.left), self.literal_url(expr.right)
            return left + right if left and right else ""
        if isinstance(expr, ast.JoinedStr):
            parts = [self.literal_url(part) for part in expr.values]
            return "".join(parts) if all(parts) else ""
        if isinstance(expr, ast.FormattedValue) and not expr.format_spec and expr.conversion == -1:
            return self.literal_url(expr.value)
        return _literal(expr)

    def visit_Import(self, node):
        for alias in node.names:
            if alias.name in {"requests", "httpx"}:
                self.names[alias.asname or alias.name] = alias.name

    def visit_ImportFrom(self, node):
        if not node.level and node.module in {"requests", "httpx"}:
            for alias in node.names:
                self.names[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def visit_FunctionDef(self, node):
        old = self.names, self.clients, self.constants
        self.constants = self.constants.copy()
        self.names, self.clients = self.names.copy(), self.clients.copy()
        for arg in (*node.args.args, *node.args.posonlyargs, *node.args.kwonlyargs):
            self.names.pop(arg.arg, None)
            self.clients.pop(arg.arg, None)
            self.constants.pop(arg.arg, None)
        self.generic_visit(node)
        self.names, self.clients, self.constants = old

    visit_AsyncFunctionDef = visit_FunctionDef

    def qualified(self, expr):
        if isinstance(expr, ast.Name):
            return self.names.get(expr.id, "")
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            return self.names.get(expr.value.id, "") + "." + expr.attr
        return ""

    def client(self, expr):
        if isinstance(expr, ast.Call) and self.qualified(expr.func) in {
            "httpx.Client",
            "httpx.AsyncClient",
            "requests.Session",
        }:
            return next(
                (self.literal_url(k.value) for k in expr.keywords if k.arg == "base_url"), ""
            )
        return None

    def bind(self, target, value):
        if isinstance(target, ast.Name):
            base = self.client(value)
            self.constants.pop(target.id, None)
            if _literal(value).startswith(("https://", "http://")):
                self.constants[target.id] = value.value
            self.names.pop(target.id, None)
            self.clients.pop(target.id, None)
            if base is not None:
                self.clients[target.id] = base

    def visit_Assign(self, node):
        self.generic_visit(node)
        for target in node.targets:
            self.bind(target, node.value)

    def visit_withitem(self, node):
        self.generic_visit(node)
        self.bind(node.optional_vars, node.context_expr)

    def visit_Call(self, node):
        self.generic_visit(node)
        module, _, method = self.qualified(node.func).partition(".")
        base = ""
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            name = node.func.value.id
            if name in self.clients:
                module, method, base = "client", node.func.attr, self.clients[name]
        if module not in {"requests", "httpx", "client"} or method not in METHODS | {"request"}:
            return
        args = list(node.args)
        kwargs = {k.arg: k.value for k in node.keywords}
        if method == "request":
            method = _literal(args.pop(0) if args else kwargs.get("method")).lower()
        target = _target(self.literal_url(args[0] if args else kwargs.get("url")), base)
        if not target or method not in METHODS:
            self.report.warnings.append(f"{self.name}:{node.lineno} unresolved or sensitive URL")
            return
        self.report.calls.append(Call(self.name, node.lineno, method.upper(), *target))


def discover(root: Path) -> Discovery:
    if not root.is_dir():
        raise ConfigError(f"Not a repository directory: {root}")
    result = Discovery()
    for directory, children, files in os.walk(root):
        here = Path(directory)
        children[:] = sorted(
            d
            for d in children
            if not d.startswith(".")
            and d not in SKIP
            and not (here / d / "pyvenv.cfg").exists()
            and not (here / d).is_symlink()
        )
        for filename in sorted(files):
            path = here / filename
            if path.suffix != ".py" or filename.startswith("test_") or path.is_symlink():
                continue
            name = path.relative_to(root).as_posix()
            try:
                _Calls(name, result).visit(ast.parse(path.read_bytes()))
            except (OSError, SyntaxError, ValueError, RecursionError):
                result.warnings.append(f"{name} could not be parsed")
    return result


def initialize(root: Path, report: Discovery) -> Path:
    path = root / "driftpilot.yaml"
    apis = {}
    origins = {}
    for origin, method, route in sorted({(c.origin, c.method, c.path) for c in report.calls}):
        if origin not in origins:
            label = re.sub("[^a-z0-9]+", "_", urlsplit(origin).netloc).strip("_")
            origins[origin] = f"api_{label}_{len(origins) + 1}"
        api = apis.setdefault(origins[origin], {"base_url": origin, "endpoints": []})
        endpoints = api["endpoints"]
        endpoints.append(
            dict(
                id=f"{method.lower()}_{len(endpoints) + 1}", method=method, path=route, probe=False
            )
        )
    if not apis:
        raise ConfigError("No supported endpoints")
    config = dict(
        version=1,
        apis=apis,
        code=dict(
            paths=["."],
            exclude=[
                "tests/*",
                "*/tests/*",
                "test_*.py",
                "*/test_*.py",
                "build/*",
                "dist/*",
                ".*/*",
            ],
        ),
        verify=dict(test_command=None),
    )
    DriftConfig.model_validate({**config, "config_dir": root.resolve()})
    body = "# Review every host and path before enabling individual probes.\n"
    body += yaml.safe_dump(config, sort_keys=False)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(body)
    except FileExistsError:
        raise ConfigError(f"{path} already exists. Use discover to review calls.") from None
    except OSError as exc:
        raise ConfigError(f"Cannot create {path}: {exc.strerror}") from None
    return path


def diagnose(cfg: DriftConfig) -> tuple[list[str], list[str]]:
    errors, notes = [], []
    for path in cfg.code.paths:
        if not path.exists():
            errors.append(f"Missing source path {path}")
    if not cfg.code.paths:
        errors.append("No code paths configured")
    if not (cfg.resolved_test_command() or "").strip():
        notes.append("Set verify.test_command before using AI repairs.")
    seen = set()
    enabled = 0
    store = ContractStore(cfg.state_dir)
    for name, api in cfg.apis.items():
        if any(ep.kind == "http" for ep in api.endpoints):
            try:
                url = urlsplit(api.base_url)
                valid = (
                    url.scheme in {"http", "https"}
                    and url.hostname
                    and url.username is None
                    and not url.query
                    and not url.fragment
                    and url.port != 0
                )
            except ValueError:
                valid = False
            if not valid:
                errors.append(f"{name} requires an HTTP(S) base_url without credentials or query")
        for ep in api.endpoints:
            key = ep.method, re.sub(r"\{[^}]+\}", "{}", ep.path or "").rstrip("/")
            if ep.kind == "http":
                if key in seen:
                    errors.append(f"{name}.{ep.id} has an ambiguous method and path")
                seen.add(key)
                if not ep.probe:
                    continue
                if ep.method not in {"GET", "HEAD"} and not cfg.probe.allow_unsafe_methods:
                    errors.append(f"{name}.{ep.id} cannot be probed with current method settings")
                    continue
            enabled += 1
            if store.load("baseline", name, ep.id) is None:
                notes.append(f"{name}.{ep.id} needs a baseline. Run driftpilot snapshot.")
    if not enabled:
        errors.append("No active endpoints. Review the routes and enable selected probes.")
    return errors, notes
