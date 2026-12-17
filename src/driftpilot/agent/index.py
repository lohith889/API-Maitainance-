"""AST evidence, never imports application modules."""

import ast
import re
from collections import defaultdict
from pathlib import PurePosixPath
from typing import Mapping

from driftpilot.onboarding import METHODS, Discovery, _Calls


def _module(name):
    return name.removeprefix("src/").removesuffix(".py").removesuffix("/__init__").replace("/", ".")


class Index:
    def __init__(self, files: Mapping[str, str]):
        self.files = files
        self.unparsed = []
        self.uncertain = set()
        self.dependencies = {name: set() for name in files}
        self.symbols = defaultdict(list)
        self.calls = Discovery()
        modules = defaultdict(set)
        for path in files:
            modules[_module(path)].add(path)
        for path, source in files.items():
            try:
                tree = ast.parse(source)
                _Calls(path, self.calls).visit(tree)
            except (SyntaxError, ValueError, RecursionError):
                self.unparsed.append(path)
                continue
            known = {c.line for c in self.calls.calls if c.file == path}
            package = _module(path).split(".")
            if not path.endswith("/__init__.py"):
                package.pop()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    self.symbols[path].append((node.name, node.lineno))
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in METHODS | {"request"} and node.lineno not in known:
                        self.uncertain.add(path)
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.dependencies[path].update(modules.get(alias.name, ()))
                elif isinstance(node, ast.ImportFrom):
                    base = package[: len(package) - node.level + 1] if node.level else []
                    mod = ".".join(base + ([node.module] if node.module else []))
                    self.dependencies[path].update(modules.get(mod, ()))
                    for alias in node.names:
                        self.dependencies[path].update(modules.get(f"{mod}.{alias.name}", ()))
            self.dependencies[path].discard(path)
        self.uncertain.update(w.split(":", 1)[0] for w in self.calls.warnings)

    def related(self, path: str) -> list[str]:
        """Both directions are leads, never proof of a dependency on an endpoint."""
        seen = {path}
        queue = [path]
        while queue:
            name = queue.pop()
            adjacent = self.dependencies[name] | {
                caller for caller, imports in self.dependencies.items() if name in imports
            }
            queue.extend(adjacent - seen)
            seen.update(adjacent)
        return sorted(seen)

    def targets(self, origin: str, method: str, route: str) -> list[str]:
        url = origin.rstrip("/") + "/" + route.lstrip("/")
        return sorted(
            {c.file for c in self.calls.calls if c.origin + c.path == url and c.method == method}
        )

    def search(self, query: str, *, symbol: bool = False):
        if not query or len(query) > 160:
            raise ValueError("Use a search term of 1 to 160 characters")
        match = re.compile(r"\b" + re.escape(query) + r"\b" if symbol else re.escape(query))
        found = {}
        for path, source in self.files.items():
            lines = [n for n, line in enumerate(source.splitlines(), 1) if match.search(line)]
            if lines:
                found[path] = lines[:20]
                if len(found) >= 60:
                    break
        return found

    def references(self, symbol):
        return self.search(symbol, symbol=True)

    def outline(self, path):
        return {
            "symbols": self.symbols[path][:100],
            "imports": sorted(self.dependencies[path]),
            "imported_by": [p for p, deps in self.dependencies.items() if path in deps][:60],
        }


def is_test(name):
    path = PurePosixPath(name.lower())
    return (
        bool({"test", "tests"} & set(path.parts))
        or path.name.startswith("test_")
        or path.name.endswith("_test.py")
        or path.name == "conftest.py"
    )
