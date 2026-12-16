"""Move the credential from where the provider no longer reads it to where it does.

For each call that passes it as a literal entry (``params={"api_key": KEY}`` or
``headers={"Authorization": f"Bearer {KEY}"}``) this removes the old entry and adds the new one:

* the old entry goes away without disturbing its neighbours (first, middle, last or only entry;
  the whole ``params=``/``headers=`` keyword if it was the only entry);
* the new entry goes first into an existing ``headers=``/``params=`` dict literal, or becomes a
  new keyword after the call's last argument.

Anything this cannot do exactly (a dict built elsewhere, a value that is not a plain
``"<scheme> " + secret``) skips the whole fix with a reason; the caller then leaves it to a person.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass

from driftpilot.classify import Finding, relative_path, uses_placement
from driftpilot.config import DriftConfig
from driftpilot.fixers.edit import Edit, FixResult, check_overlaps, read_scanned, splice
from driftpilot.usage import AuthSite, UsageIndex, line_starts

_ATOM = re.compile(
    rb"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[^\[\]]*\]|\([^()]*\))*$"
)
_NAME = re.compile(rb"^[A-Za-z_][A-Za-z0-9_.]*$")


class _Skip(Exception):
    """This site cannot be fixed exactly; the message says why."""


@dataclass
class _Source:
    data: bytes
    tree: ast.Module
    starts: list[int]

    def start(self, node: ast.AST) -> int:
        return self.starts[node.lineno - 1] + node.col_offset  # type: ignore[attr-defined]

    def end(self, node: ast.AST) -> int:
        return self.starts[node.end_lineno - 1] + node.end_col_offset  # type: ignore[attr-defined]

    def text(self, node: ast.AST) -> bytes:
        return self.data[self.start(node) : self.end(node)]


def plan(finding: Finding, usage: UsageIndex, cfg: DriftConfig) -> FixResult:
    change = finding.change
    old, new = change.old or {}, change.new or {}
    if change.kind != "auth_changed":
        return _skip("this finding is not an auth change")
    if new.get("placement") not in ("query", "header") or not new.get("name"):
        return _skip("the new auth placement is unknown")

    sites = [s for s in usage.auth_sites if s.api == change.api]
    if any(not s.literal for s in sites):
        return _skip(
            "a call passes its params/headers from a variable or **unpacking, "
            "so the credential cannot be found there"
        )
    old_sites = [s for s in sites if uses_placement(s, old)]
    if not old_sites:
        return _skip("no call passes the credential the old way")

    sources: dict = {}
    per_file: dict = {}
    lines: list[str] = []
    seen = set()
    try:
        for site in old_sites:
            marker = (site.file, site.call_span, site.kwarg, site.key)
            if marker in seen:
                continue
            seen.add(marker)
            where = f"{relative_path(site.file, cfg.config_dir)}:{site.line}"
            if site.file not in sources:
                sources[site.file] = _load(site.file, usage)
            edits, entry = _plan_site(sources[site.file], site, old, new, where)
            per_file.setdefault(site.file, []).extend(edits)
            lines.append(
                f"{where}: move {site.key!r} from {site.kwarg} to " + _describe(new, entry)
            )
        edits = [e for file_edits in per_file.values() for e in file_edits]
        check_overlaps(edits)
        for file, file_edits in per_file.items():  # the result must still be Python
            ast.parse(splice(sources[file].data, file_edits))
    except _Skip as reason:
        return FixResult(edits=[], skipped_reason=str(reason))
    except (SyntaxError, ValueError):
        return _skip("the edit would not leave valid Python (an unusual way of writing the call)")
    except Exception as exc:  # EditError from check_overlaps
        return _skip(str(exc))
    return FixResult(edits=edits, suggestion="\n".join(lines))


def _skip(reason: str) -> FixResult:
    return FixResult(edits=[], skipped_reason=reason)


def _load(file, usage: UsageIndex) -> _Source:
    data = read_scanned(file, usage.file_hashes)
    if data is None:
        raise _Skip(f"{file}: the file changed since the scan")
    return _Source(data, ast.parse(data), line_starts(data))


def _describe(new: dict, entry: bytes) -> str:
    where = "headers" if new["placement"] == "header" else "params"
    return f"{where} as {entry.decode('utf-8', 'replace')}"


# --------------------------------------------------------------------------- one call


def _plan_site(
    src: _Source, site: AuthSite, old: dict, new: dict, where: str
) -> tuple[list[Edit], bytes]:
    call = _find_call(src, site)
    keyword = next((k for k in call.keywords if k.arg == site.kwarg), None)
    if keyword is None or not isinstance(keyword.value, ast.Dict):
        raise _Skip(f"{where}: {site.kwarg}= is not a dict literal")
    entries = keyword.value
    index = _entry_index(entries, site)
    secret = _credential(src, entries.values[index], old, where)
    entry = _new_entry(new, secret)

    edits = [
        _removal(src, call, keyword, entries, index, site),
        _insertion(src, call, new, entry, where, site.file),
    ]
    return edits, entry


def _find_call(src: _Source, site: AuthSite) -> ast.Call:
    wanted = (site.call_span.start, site.call_span.end)
    for node in ast.walk(src.tree):
        if isinstance(node, ast.Call) and (src.start(node), src.end(node)) == wanted:
            return node
    raise _Skip(f"{site.file}:{site.line}: the call is not where the scan saw it")


def _entry_index(entries: ast.Dict, site: AuthSite) -> int:
    for i, key in enumerate(entries.keys):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            same = (
                key.value.lower() == site.key.lower()
                if site.kwarg == "headers"
                else (key.value == site.key)
            )
            if same:
                return i
    raise _Skip(f"{site.file}:{site.line}: the {site.key!r} entry is not where the scan saw it")


# --------------------------------------------------------------------------- the credential


def _credential(src: _Source, value: ast.expr, old: dict, where: str) -> bytes:
    """The source of the secret itself, without a header scheme such as ``Bearer``."""
    raw = src.text(value)
    scheme = old.get("scheme") if old.get("placement") == "header" else None
    if not scheme:
        return raw
    prefix = f"{scheme} "
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
        left = value.left
        if isinstance(left, ast.Constant) and left.value == prefix:
            return src.text(value.right)
    pattern = re.compile(
        rb"^[fF](?P<q>[\"'])" + re.escape(prefix.encode()) + rb"\{(?P<expr>[^{}!:]+)\}(?P=q)$"
    )
    match = pattern.match(raw)
    if match:
        return match.group("expr").strip()
    raise _Skip(f"{where}: the value is not a plain {scheme!r} followed by the credential")


def _new_entry(new: dict, secret: bytes) -> bytes:
    key = json.dumps(new["name"]).encode("utf-8")
    if new["placement"] == "query" or not new.get("scheme"):
        return key + b": " + secret
    scheme = new["scheme"]
    if _NAME.match(secret) and "{" not in scheme and '"' not in scheme:
        return key + b": " + f'f"{scheme} {{'.encode() + secret + b'}"'
    operand = secret if _ATOM.match(secret) else b"(" + secret + b")"
    return key + b": " + json.dumps(f"{scheme} ").encode() + b" + " + operand


# --------------------------------------------------------------------------- removing


def _removal(
    src: _Source,
    call: ast.Call,
    keyword: ast.keyword,
    entries: ast.Dict,
    index: int,
    site: AuthSite,
) -> Edit:
    count = len(entries.keys)
    if count == 1:  # the only entry: the whole params=/headers= keyword goes
        start, end = _keyword_range(src, call, keyword)
    elif index < count - 1:  # from its key to the next entry's key
        start, end = _entry_start(src, entries, index), _entry_start(src, entries, index + 1)
    else:  # the last of several: from the end of the previous value (and the comma) to its end
        start, end = src.end(entries.values[index - 1]), src.end(entries.values[index])
    return Edit(site.file, start, end, b"")


def _entry_start(src: _Source, entries: ast.Dict, index: int) -> int:
    key = entries.keys[index]
    if key is not None:
        return src.start(key)
    stop = src.start(entries.values[index])  # {**other}: the entry starts at the `**`
    head = src.data[:stop].rstrip()
    if not head.endswith(b"**"):
        raise _Skip("an unusual dict entry follows the credential")
    return len(head) - 2


def _keyword_range(src: _Source, call: ast.Call, keyword: ast.keyword) -> tuple[int, int]:
    items = sorted([*call.args, *call.keywords], key=src.start)
    position = next(i for i, item in enumerate(items) if item is keyword)
    if position + 1 < len(items):
        return src.start(keyword), src.start(items[position + 1])
    if position > 0:
        return src.end(items[position - 1]), src.end(keyword)
    return src.start(keyword), src.end(keyword)


# --------------------------------------------------------------------------- adding


def _insertion(src: _Source, call: ast.Call, new: dict, entry: bytes, where: str, file) -> Edit:
    target = "headers" if new["placement"] == "header" else "params"
    existing = next((k for k in call.keywords if k.arg == target), None)
    if existing is None:
        items = [*call.args, *call.keywords]
        after = max(src.end(item) for item in items)
        return Edit(file, after, after, b", " + target.encode() + b"={" + entry + b"}")
    if not isinstance(existing.value, ast.Dict):
        raise _Skip(f"{where}: {target}= is not a dict literal, so the credential cannot be added")
    entries = existing.value
    if not entries.keys:
        at = src.start(entries) + 1
        return Edit(file, at, at, entry)
    first = _entry_start(src, entries, 0)
    gap = src.data[src.start(entries) + 1 : first]
    if b"\n" in gap:  # a multi-line dict: the new entry gets a line of its own
        at = src.start(entries) + 1
        return Edit(file, at, at, gap + entry + b",")
    return Edit(file, first, first, entry + b", ")
