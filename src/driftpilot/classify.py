"""Turning changes into findings (CLAUDE.md section 4.9).

``classify(changes, usage, cfg)`` decides, for each ``Change``, how much it matters to *this*
codebase: BREAKING (the code will fail or misbehave), RISKY (it might, or the usage could not be
traced) or SAFE, and which fix applies. The first matching row of the table in section 4.9 wins.

Unknown is never SAFE (S7): if an endpoint has any unresolved read, a field change that would be
SAFE becomes RISKY.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict

from driftpilot.config import DriftConfig
from driftpilot.diff import AUTO_FIX_CONFIDENCE, Change, ChangeKind
from driftpilot.shape import is_descendant, last_segment
from driftpilot.usage import AuthSite, FieldRead, PaginationSite, UsageIndex

Severity = Literal["BREAKING", "RISKY", "SAFE"]

_RANK: dict[str, int] = {"BREAKING": 0, "RISKY": 1, "SAFE": 2}
_KIND_ORDER = {kind: i for i, kind in enumerate(get_args(ChangeKind))}

_FIELD_KINDS = frozenset(
    {"field_removed", "field_renamed", "type_changed", "became_nullable", "presence_dropped"}
)
_SCALARS = frozenset({"str", "int", "float", "bool"})
_NUMBERS = frozenset({"int", "float"})
_CONTAINERS = frozenset({"object", "array"})
# contexts in which a scalar that became an object/array breaks the code outright
_BREAKS_ON_CONTAINER = frozenset(
    {"concat_str", "arithmetic", "add_unknown", "format", "numeric_cast", "compare"}
)
UNTRACED = "usage of this response could not be fully traced"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UsageRef(_Model):
    file: str  # posix path relative to the config dir
    line: int
    col: int
    path: str | None
    access: str
    context: str


class FixPlan(_Model):
    strategy: Literal["auto", "assisted", "none"]
    fixer: Literal["rename_key", "type_coerce", "auth_move", "pagination", "llm"] | None = None
    description: str
    suggestion: str | None = None  # human-readable snippet (filled by fixers.attach_suggestions)


class Finding(_Model):
    id: str  # == change.id
    change: Change
    severity: Severity
    usages: list[UsageRef]  # the reads/sites behind the decision, sorted by file and line
    fix: FixPlan
    source: Literal["probe", "runtime"] = "probe"


def classify(
    changes: list[Change],
    usage: UsageIndex,
    cfg: DriftConfig,
    *,
    source: Literal["probe", "runtime"] = "probe",
) -> list[Finding]:
    """One ``Finding`` per change, most severe first (then by api, endpoint and path).

    ``source`` says where the changes came from: a probe, or the runtime watcher.
    """
    classifier = _Classifier(usage, cfg.config_dir, source)
    return sort_findings([classifier.classify(change) for change in changes])


def sort_findings(findings: Iterable[Finding]) -> list[Finding]:
    """BREAKING, then RISKY, then SAFE; within each by api, endpoint and path. Deterministic."""
    return sorted(
        findings,
        key=lambda f: (
            _RANK[f.severity],
            f.change.api,
            f.change.endpoint_id,
            f.change.path or "",
            f.change.new_path or "",
            _KIND_ORDER[f.change.kind],
            f.id,
        ),
    )


def relative_path(file: Path | str, root: Path) -> str:
    """``file`` relative to ``root`` in posix form; absolute posix if it lies elsewhere."""
    path = Path(file)
    for candidate, base in ((path, root), (_resolved(path), _resolved(root))):
        try:
            return candidate.relative_to(base).as_posix()
        except ValueError:
            continue
    return path.as_posix()


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


# --------------------------------------------------------------------------- the classifier


class _Verdict:
    """Severity, plan and the usages that led to them."""

    def __init__(
        self,
        severity: Severity,
        strategy: Literal["auto", "assisted", "none"],
        fixer: str | None,
        description: str,
        usages: Iterable[UsageRef] = (),
    ) -> None:
        self.severity = severity
        self.plan = FixPlan(strategy=strategy, fixer=fixer, description=description)  # type: ignore[arg-type]
        self.usages = list(usages)


class _Classifier:
    def __init__(
        self, usage: UsageIndex, root: Path, source: Literal["probe", "runtime"] = "probe"
    ) -> None:
        self.root = root
        self.source = source
        self.used = usage.used_endpoints()
        self.reads: dict[tuple[str, str], list[FieldRead]] = defaultdict(list)
        for read in usage.reads:
            self.reads[(read.api, read.endpoint_id)].append(read)
        self.auth: dict[str, list[AuthSite]] = defaultdict(list)
        for site in usage.auth_sites:
            self.auth[site.api].append(site)
        self.pages: dict[tuple[str, str], list[PaginationSite]] = defaultdict(list)
        for page in usage.pagination_sites:
            self.pages[(page.api, page.endpoint_id)].append(page)

    # ---- entry

    def classify(self, change: Change) -> Finding:
        verdict = self._verdict(change)
        return Finding(
            id=change.id,
            change=change,
            severity=verdict.severity,
            usages=_sorted_refs(verdict.usages),
            fix=verdict.plan,
            source=self.source,
        )

    def _verdict(self, c: Change) -> _Verdict:
        name = f"{c.api}.{c.endpoint_id}"
        if (c.api, c.endpoint_id) not in self.used:  # row 1
            return _Verdict("SAFE", "none", None, f"Nothing in your code uses {name}.")
        if c.kind == "field_added":  # row 2
            return _Verdict("SAFE", "none", None, "New field; nothing in your code depends on it.")
        if c.kind in _FIELD_KINDS:
            verdict = self._field_change(c)
            unresolved = [
                r
                for r in self.reads[(c.api, c.endpoint_id)]
                if r.path is None and _may_hide(r, c.path)
            ]
            if verdict.severity == "SAFE" and unresolved:  # S7
                verdict = _Verdict(
                    "RISKY",
                    "assisted",
                    "llm",
                    UNTRACED,
                    [*verdict.usages, *(self._read_ref(r) for r in unresolved)],
                )
            return verdict
        if c.kind == "status_changed":
            return self._status(c)
        if c.kind == "auth_changed":
            return self._auth(c)
        if c.kind == "pagination_changed":
            return self._pagination(c)
        return _Verdict(  # row 20: endpoint_unreachable
            "RISKY",
            "none",
            None,
            f"{name} could not be probed ({_unreachable_reason(c)}); "
            "its contract was not compared.",
        )

    # ---- field changes (rows 3-11)

    def _field_change(self, c: Change) -> _Verdict:
        assert c.path is not None
        affected = [
            r
            for r in self.reads[(c.api, c.endpoint_id)]
            if r.path is not None and _covers(c.path, r.path)
        ]
        refs = [self._read_ref(r) for r in affected]
        if not affected:  # row 3
            return _Verdict("SAFE", "none", None, "No code reads this field.")
        strict = any(r.access == "subscript" for r in affected)
        field = last_segment(c.path) or c.path

        if c.kind == "field_renamed":
            assert c.new_path is not None
            new_field = last_segment(c.new_path) or c.new_path
            moved = f"{field} -> {new_field}"
            typed = "type_change" in c.details
            if c.confidence >= AUTO_FIX_CONFIDENCE and not typed:  # row 4
                places = sum(1 for r in affected if r.path == c.path and r.key_span is not None)
                return _Verdict(
                    "BREAKING",
                    "auto",
                    "rename_key",
                    f"Rename the key {moved} at {_places(places or len(affected))}.",
                    refs,
                )
            why = "its type changed too" if typed else f"confidence {c.confidence:.2f}"
            return _Verdict(  # row 5
                "BREAKING",
                "assisted",
                "llm",
                f"Probably renamed {moved} ({why}): review the {_places(len(affected))} "
                "that read it.",
                refs,
            )
        if c.kind == "field_removed":
            if strict:  # row 6
                return _Verdict(
                    "BREAKING",
                    "assisted",
                    "llm",
                    f"Field {field} was removed: {_places(len(affected))} will raise KeyError.",
                    refs,
                )
            return _Verdict(  # row 7
                "RISKY",
                "assisted",
                "llm",
                f"Field {field} was removed: {_places(len(affected))} will see a missing value.",
                refs,
            )
        if c.kind == "type_changed":  # row 8
            return self._type_changed(c, affected, refs)
        if c.kind == "became_nullable":  # row 9
            return _Verdict(
                "RISKY",
                "assisted",
                "llm",
                f"Field {field} can now be null: check the {_places(len(affected))} that read it.",
                refs,
            )
        # presence_dropped
        if strict:  # row 10
            return _Verdict(
                "RISKY",
                "assisted",
                "llm",
                f"Field {field} is sometimes missing now: {_places(len(affected))} index it "
                "directly.",
                refs,
            )
        return _Verdict(  # row 11
            "SAFE",
            "none",
            None,
            f"Field {field} is sometimes missing; your reads tolerate that.",
            refs,
        )

    def _type_changed(self, c: Change, affected: list[FieldRead], refs: list[UsageRef]) -> _Verdict:
        old, new = frozenset(c.old or ()), frozenset(c.new or ())
        worst: Severity = "SAFE"
        every_unsafe_read_coercible = True
        for read in affected:
            severity, cast = type_rule(old, new, read.context, exact=read.path == c.path)
            if _RANK[severity] < _RANK[worst]:
                worst = severity
            if severity != "SAFE" and cast is None:
                every_unsafe_read_coercible = False
        change = f"{_types(old)} -> {_types(new)}"
        field = last_segment(c.path or "") or ""
        if worst == "SAFE":
            return _Verdict(
                "SAFE",
                "none",
                None,
                f"Field {field} changed type ({change}); your uses cope.",
                refs,
            )
        if every_unsafe_read_coercible:
            return _Verdict(
                worst,
                "auto",
                "type_coerce",
                f"Field {field} changed type ({change}): wrap the reads that need it in a "
                "conversion.",
                refs,
            )
        return _Verdict(
            worst,
            "assisted",
            "llm",
            f"Field {field} changed type ({change}): review {_places(len(affected))}.",
            refs,
        )

    # ---- status, auth, pagination (rows 12-19)

    @staticmethod
    def _status(c: Change) -> _Verdict:
        both_ok = all(isinstance(s, int) and 200 <= s < 300 for s in (c.old, c.new))
        if both_ok:  # row 12
            return _Verdict(
                "SAFE", "none", None, f"Status changed {c.old} -> {c.new}; both succeed."
            )
        return _Verdict(  # row 13
            "BREAKING",
            "none",
            None,
            f"Status changed {c.old} -> {c.new}; the call no longer succeeds.",
        )

    def _auth(self, c: Change) -> _Verdict:
        sites = self.auth[c.api]
        old, new = c.old or {}, c.new or {}
        old_sites = [s for s in sites if uses_placement(s, old)]
        new_sites = [s for s in sites if uses_placement(s, new)]
        dynamic = [s for s in sites if not s.literal]
        refs = [self._site_ref(s) for s in (*old_sites, *new_sites, *dynamic)]
        move = f"{_placement(old)} -> {_placement(new)}"
        if new_sites and not old_sites:  # row 14
            return _Verdict(
                "SAFE", "none", None, f"Auth moved {move}; your code already uses it.", refs
            )
        if old_sites and not dynamic:  # row 15
            return _Verdict(
                "BREAKING",
                "auto",
                "auth_move",
                f"Auth moved {move}: move the credential in {_places(len(old_sites), 'call')}.",
                refs,
            )
        return _Verdict(  # row 16
            "BREAKING",
            "assisted",
            "llm",
            f"Auth moved {move}: update how your code passes the credential.",
            refs,
        )

    def _pagination(self, c: Change) -> _Verdict:
        sites = self.pages[(c.api, c.endpoint_id)]
        old, new = c.old or {}, c.new or {}
        move = f"{_style(old)} -> {_style(new)}"
        refs = [self._page_ref(s) for s in sites]
        uses_new = [s for s in sites if _uses_style(s, new)]
        uses_old = [s for s in sites if _uses_style(s, old)]
        if uses_new and not uses_old:  # row 17
            return _Verdict(
                "SAFE", "none", None, f"Pagination moved {move}; your loop follows it.", refs
            )
        if sites:  # row 18
            return _Verdict(
                "BREAKING",
                "assisted",
                "pagination",
                f"Pagination moved {move}: rewrite the paging loop.",
                refs,
            )
        return _Verdict(  # row 19
            "RISKY",
            "none",
            None,
            f"Pagination moved {move}, and no paging loop was found in your code.",
        )

    # ---- references

    def _read_ref(self, read: FieldRead) -> UsageRef:
        return UsageRef(
            file=relative_path(read.file, self.root),
            line=read.line,
            col=read.col,
            path=read.path,
            access=read.access,
            context=read.context,
        )

    def _site_ref(self, site: AuthSite) -> UsageRef:
        return UsageRef(
            file=relative_path(site.file, self.root),
            line=site.line,
            col=0,
            path=None,
            access=site.kwarg,
            context="auth_site",
        )

    def _page_ref(self, site: PaginationSite) -> UsageRef:
        return UsageRef(
            file=relative_path(site.file, self.root),
            line=site.line,
            col=0,
            path=None,
            access="loop",
            context="pagination_site",
        )


# --------------------------------------------------------------------------- the rules


def _covers(path: str, read_path: str) -> bool:
    """True if a read at ``read_path`` reads ``path`` itself or something below it."""
    if read_path == path:
        return True
    try:
        return is_descendant(read_path, path)
    except ValueError:
        return False


def _may_hide(read: FieldRead, path: str | None) -> bool:
    """Could the value an unresolved read lost have held reads of ``path``?

    A lost value at ``lost_path`` can only hide reads at or below it, and a change at or above
    it matters to them. Without that information (``lost_path`` is None) any change might.
    """
    lost = read.lost_path
    if lost is None or path is None:
        return True
    try:
        return path == lost or is_descendant(path, lost) or is_descendant(lost, path)
    except ValueError:
        return True


def type_rule(
    old: frozenset[str], new: frozenset[str], context: str, *, exact: bool
) -> tuple[Severity, str | None]:
    """Severity of one read after a type change, and the cast that fixes it (or None).

    The cast is the name of the builtin to wrap the read in: ``"str"``, ``"int"`` or
    ``"float"``. A read that needs no fix is SAFE; one that no cast fixes has cast None.
    """
    if not exact:
        # A read below the path: it needs the value to still be an object or an array.
        return ("BREAKING", None) if not new & _CONTAINERS else ("RISKY", None)
    if not old or not old <= _SCALARS:
        return "RISKY", None  # e.g. an object that became a string: no rule says it is fine
    if new & _CONTAINERS:  # scalar -> object / array
        return ("BREAKING" if context in _BREAKS_ON_CONTAINER else "RISKY"), None
    # scalar -> scalar
    if context in ("format", "numeric_cast"):
        return "SAFE", None
    if context == "concat_str" or (context == "add_unknown" and old <= {"str"}):
        return ("BREAKING", "str") if new - {"str"} else ("RISKY", None)
    if context == "arithmetic" or (context == "add_unknown" and old <= _NUMBERS):
        if "str" in new:
            return "BREAKING", "int" if old == {"int"} else "float"
        if old == {"int"} and "float" in new and new <= _NUMBERS:
            return "RISKY", None
        if "float" in old and new == {"int"}:
            return "SAFE", None
        return "RISKY", None
    if context == "iterate":
        return ("RISKY" if new & {"str", "array"} else "BREAKING"), None
    return "RISKY", None  # compare, bool_test, passed, stored, other


def uses_placement(site: AuthSite, placement: dict) -> bool:
    """True if a literal auth site passes the credential the way ``placement`` describes."""
    kind, name = placement.get("placement"), placement.get("name")
    if not site.literal or not isinstance(name, str):
        return False
    if kind == "query":
        return site.kwarg == "params" and site.key == name
    if kind == "header":
        return site.kwarg == "headers" and site.key.lower() == name.lower()
    return False


def _uses_style(site: PaginationSite, style: dict) -> bool:
    request_param, response_field = style.get("request_param"), style.get("response_field")
    return (request_param is not None and site.request_param == request_param) or (
        response_field is not None and site.response_field == response_field
    )


# --------------------------------------------------------------------------- text helpers


def _sorted_refs(refs: Iterable[UsageRef]) -> list[UsageRef]:
    unique = {r.model_dump_json(): r for r in refs}
    return sorted(
        unique.values(),
        key=lambda r: (r.file, r.line, r.col, r.path or "", r.access, r.context),
    )


def _places(count: int, noun: str = "place") -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _types(types: Iterable[str]) -> str:
    return "|".join(sorted(types))


def _placement(auth: dict) -> str:
    if auth.get("placement") in (None, "none"):
        return "none"
    return f"{auth['placement']} {auth.get('name')}"


def _style(pagination: dict) -> str:
    return str(pagination.get("style", "none"))


def _unreachable_reason(c: Change) -> str:
    new = c.new if isinstance(c.new, dict) else {}
    return f"{new.get('error') or 'error'}, status {new.get('status')}"
