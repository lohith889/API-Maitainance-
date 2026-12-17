"""Candidate changes stay in memory. No model action writes into the checkout."""

import ast
import difflib
import fnmatch
import sys
from pathlib import PurePosixPath

from .index import Index, is_test
from .loop import Action
from .sandbox import Sandbox, Snapshot, safe_name


def _imports(source):
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return names


class Workspace:
    def __init__(self, snapshot: Snapshot, cfg, box: Sandbox):
        self.snapshot = snapshot
        self.cfg = cfg
        self.box = box
        self.files = dict(snapshot.files)
        self.index = Index(self.files)
        self.read = set()
        self.plan = set()
        self.tests = []
        self.imports = set(sys.stdlib_module_names)
        for path, source in self.files.items():
            self.imports.add(path.removeprefix("src/").split("/")[0].removesuffix(".py"))
            if path not in self.index.unparsed:
                self.imports.update(_imports(source))

    def allowed(self, path):
        if not safe_name(path) or is_test(path):
            return False
        if any(fnmatch.fnmatchcase(path, p) for p in self.cfg.code.exclude):
            return False
        full = self.snapshot.root / path
        return any(full == root or full.is_relative_to(root) for root in self.cfg.code.paths)

    def changes(self):
        return sorted(p for p, s in self.files.items() if s != self.snapshot.files.get(p))

    def patch(self):
        lines = []
        for path in self.changes():
            before = self.snapshot.files.get(path, "")
            left = "a/" + path if path in self.snapshot.files else "/dev/null"
            for line in difflib.unified_diff(
                before.splitlines(True),
                self.files[path].splitlines(True),
                fromfile=left,
                tofile="b/" + path,
            ):
                lines.append(
                    line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                )
        return "".join(lines)

    def __call__(self, a: Action):
        path = a.path
        if a.tool == "list":
            return [p for p in self.files if a.target in p][:150]
        if a.tool in ("search", "references"):
            return self.index.search(a.target, symbol=a.tool == "references")
        if a.tool == "outline":
            return self.index.outline(path)
        if a.tool == "related":
            return self.index.related(path)[:100]
        if a.tool == "read":
            start = max(0, int(a.target or "1") - 1)
            text = "".join(self.files[path].splitlines(True)[start : start + 100])
            if not start and len(text) <= 4900 and text == self.files[path]:
                self.read.add(path)
            return text[:4900]
        if a.tool == "plan":
            paths = {p.strip() for p in path.split(",")}
            denied = sorted(p for p in paths if not self.allowed(p))
            if denied:
                raise ValueError(
                    "Remove protected tests and out-of-scope paths from the edit plan: "
                    + ", ".join(denied)
                )
            if not a.value.strip() or len(paths) > 10:
                raise ValueError("Plan requires rationale and up to ten source paths")
            if not set(self.changes()) <= paths:
                raise ValueError("Keep previous edits in the plan or discard them first")
            self.plan = paths
            return "Plan accepted. Edit the candidate and test."
        if a.tool == "edit":
            return self.edit(a)
        if a.tool == "discard":
            self.files = dict(self.snapshot.files)
            self.index = Index(self.files)
            self.plan.clear()
            self.read.clear()
            return "Original restored"
        if a.tool == "test":
            if len(self.tests) >= 5:
                raise ValueError("Test budget exhausted")
            result = self.box.test(self.files)
            self.tests.append(result)
            return result.status + "\n" + result.output
        raise ValueError("Unsupported tool")

    def edit(self, a):
        path = a.path
        if path not in self.plan or not self.allowed(path):
            raise ValueError("Plan must include that path")
        if path in self.files and not a.target and path not in self.read:
            raise ValueError("Read the whole file first or replace an exact unique snippet")
        if path not in self.files and any(p.lower() == path.lower() for p in self.files):
            raise ValueError("Conflicting module name")
        old = self.files.get(path, "")
        if a.target and old.count(a.target) != 1:
            raise ValueError("Target must match exactly once. Read current contents.")
        body = old.replace(a.target, a.value, 1) if a.target else a.value
        if not body.strip() or len(a.value) > 20000 or body == old:
            raise ValueError("Empty, oversized or unchanged edit")
        if PurePosixPath(path).name in {"sitecustomize.py", "usercustomize.py"}:
            raise ValueError("Interpreter customization is out of scope")
        if "\r\n" in old:
            body = body.replace("\r\n", "\n").replace("\n", "\r\n")
        try:
            if _imports(body) - self.imports:
                raise ValueError("New dependency outside approved imports")
            compile(body, path, "exec")
        except (SyntaxError, RecursionError) as exc:
            raise ValueError("Invalid Python syntax") from exc
        candidate = {**self.files, path: body}
        self.index = Index(candidate)
        self.files = candidate
        return "Updated candidate: " + ", ".join(self.changes())
