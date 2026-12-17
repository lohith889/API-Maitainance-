"""One incident in, one review bundle out. The checkout changes only with apply=True."""

import hashlib
import json
import os
import time
import uuid

from driftpilot.comparison import compare
from driftpilot.config import ConfigError
from driftpilot.contract import ContractStore

from .loop import GroqModel, clean, decide
from .sandbox import Sandbox, Snapshot, _link
from .verify import verify
from .workspace import Workspace


def directory(cfg):
    state = cfg.state_dir
    if not state.resolve().is_relative_to(cfg.config_dir):
        raise ConfigError("Agent state must stay in the project")
    folder = state / "reports" / "agent"
    for part in (state, state / "reports", folder):
        if part.exists() and _link(part):
            raise ConfigError("Linked state directories are not supported")
    return folder


def _evidence(cfg):
    store = ContractStore(cfg.state_dir)
    base = {(c.api, c.endpoint_id): c for c in store.all("baseline")}
    observed = {(c.api, c.endpoint_id): c for c in store.all("observed")}
    fingerprint = hashlib.sha256()
    for batch in (base, observed):
        for contract in batch.values():
            fingerprint.update(contract.model_dump_json().encode())
    return base, observed, compare(base, observed), fingerprint.hexdigest()


def _describe(action):
    target = action.target.strip().splitlines()[0][:80] if action.target.strip() else ""
    return {
        "list": f"list paths matching {target!r}",
        "search": f"search for {target!r}",
        "references": f"find references to {target}",
        "outline": f"outline {action.path}",
        "read": f"read {action.path}" + (f" from line {target}" if target else ""),
        "related": f"follow imports of {action.path}",
        "plan": f"plan edits to {action.path}",
        "edit": f"edit {action.path}",
        "test": "run the project's test suite in the sandbox",
        "discard": "discard all candidate edits",
    }.get(action.tool, action.tool)


def apply_candidate(work):
    """Write a verified candidate into the checkout: all files or none, hash-checked first."""
    snap = work.snapshot
    names = work.changes()
    if not names or not all(work.allowed(n) for n in names):
        raise ValueError("Nothing to apply, or an edit is outside the permitted paths")
    if not snap.current():
        raise ValueError("The checkout changed after the snapshot; nothing was applied")
    written = []
    try:
        for name in names:
            target = snap.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".driftpilot-tmp")
            tmp.write_bytes(work.files[name].encode("utf-8"))
            os.replace(tmp, target)
            written.append(name)
    except OSError:
        for name in written:
            target = snap.root / name
            if name in snap.files:
                target.write_bytes(snap.files[name].encode("utf-8"))
            else:
                target.unlink(missing_ok=True)
        raise
    return written


def run(cfg, *, model=None, box=None, oracle=None, key="", limit=24, notes=None, apply=False):
    """Investigate the saved incident. ``notes(kind, text)`` receives live progress."""

    def say(kind, text):
        if notes is not None and text:
            try:
                notes(kind, clean(str(text), secrets))
            except Exception:
                pass

    start = time.monotonic()
    job = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:10]
    folder = directory(cfg) / job
    folder.mkdir(parents=True)
    path = folder / "report.json"
    secrets = cfg.secret_values() | {key}
    data = {
        "job": job,
        "status": "running",
        "changed": [],
        "coverage": [],
        "checks": [],
        "trace": [],
    }

    def checkpoint():
        tmp = folder / "result.tmp"
        tmp.write_text(json.dumps(data, indent=2), encoding="utf8")
        tmp.replace(path)

    checkpoint()

    def finish(status, reason):
        data.update(status=status, reason=reason, seconds=round(time.monotonic() - start, 2))
        if apply and status == "verified" and data["changed"]:
            try:
                data["applied"] = apply_candidate(w)
                say("applied", "Patched the checkout: " + ", ".join(data["applied"]))
            except (OSError, ValueError) as exc:
                status = "needs_review"
                reason = "Verified, but not applied: " + str(exc)
                data.update(status=status, reason=reason)
        say("result", f"{status}: {reason}")
        lines = [
            "# DriftPilot agent",
            "",
            f"**{status}**",
            reason,
            "",
            "Job " + job,
            "Snapshot " + data.get("revision", "unavailable"),
            f"Duration {data['seconds']} s, {len(data['trace'])} actions",
            "",
            "## API and source evidence",
            *data["coverage"],
            *data.get("differences", []),
            "",
            "## Candidate changes",
            data.get("summary", ""),
            *data["changed"],
            "",
            "## Verification",
            *data["checks"],
            "",
        ]
        if data.get("applied"):
            lines.append("Applied to the checkout: " + ", ".join(data["applied"]) + ".")
            lines.append("Roll back with version control, or reverse candidate.patch.")
        else:
            lines.append(
                "The original checkout was not patched. Discard the candidate to roll back."
            )
        if data["changed"] and not data.get("applied"):
            lines.append("Review candidate.patch before applying it. It may be unverified.")
        (folder / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")
        checkpoint()
        return path

    w = None
    try:
        say("info", "Reading the repository snapshot")
        snap = Snapshot.read(cfg.config_dir)
        say("info", f"Snapshot {snap.digest[:12]}: {len(snap.files)} Python files")
        data["revision"] = snap.digest
        base, observed, comparison, digest = _evidence(cfg)
        data["contracts"] = digest
        if not base or comparison.missing_observations or comparison.missing_baselines:
            return finish("blocked", "Missing contract evidence. Run snapshot and check first.")
        if not comparison.changes:
            return finish("unaffected", "No contract differences detected.")
        data["differences"] = [
            clean(f"- {c.kind} {c.path or c.endpoint_id} {c.new_path or ''}", secrets)
            for c in comparison.changes
        ]
        for line in data["differences"]:
            say("drift", line.removeprefix("- "))
        box = box or Sandbox()
        w = Workspace(snap, cfg, box)
        incidents = []
        for pair in sorted({(c.api, c.endpoint_id) for c in comparison.changes}):
            name, endpoint = pair
            contract = observed[pair]
            if contract.error or name not in cfg.apis:
                return finish(
                    "blocked", "Unusable observation. Check connectivity and configuration."
                )
            direct = w.index.targets(cfg.apis[name].base_url, contract.method, contract.path or "")
            label = f"{name}.{endpoint} {contract.method} {contract.path}"
            data["coverage"].append(
                clean(label, secrets) + " -> " + (", ".join(direct) or "unresolved")
            )
            incidents.append(
                {
                    "endpoint": label,
                    "direct_calls": direct,
                    "old_fields": sorted(base[pair].shape.paths)[:100],
                    "new_fields": sorted(contract.shape.paths)[:100],
                }
            )
        for line in data["coverage"]:
            say("info", "Direct calls: " + line)
        if w.index.unparsed:
            data["coverage"].append("Unparsed: " + ", ".join(w.index.unparsed[:30]))
        if model is None and not key:
            return finish("needs_review", "Read-only inventory. Model sharing is disabled.")
        if w.index.unparsed:
            return finish("blocked", "Some source files could not be parsed.")
        if len(incidents) != 1:
            return finish("needs_review", "Isolate one endpoint change before running the agent.")
        if not any(p.startswith("tests/test") for p in snap.files):
            return finish("blocked", "Requires a tests/ unittest suite.")
        say("info", "Reproducing the failure with the original test suite")
        before = box.test(snap.files)
        data["checks"].append(f"Original suite: {before.status} ({before.count})")
        say("test", f"Original suite: {before.status} ({before.count} tests)")
        if before.status != "failed":
            return finish(
                "needs_review" if before.status == "passed" else "blocked",
                "No reproducible test failure. Check the isolated unittest environment.",
            )
        if model is None:
            if cfg.llm.provider != "groq":
                return finish("blocked", "Set llm.provider to groq for this agent.")
            model = GroqModel(key, cfg.llm.model)
        goal = json.dumps(
            {
                "incident": incidents,
                "changes": [c.model_dump() for c in comparison.changes][:20],
                "failure": before.output,
                "paths": list(snap.files)[:100],
            },
            default=str,
        )
        if len(goal) > 15000:
            return finish("needs_review", "Incident exceeds the context limit.")

        say("info", f"Handing the incident to the model ({cfg.llm.model})")

        def execute(action):
            data["last_tool"] = action.tool
            data["actions_started"] = data.get("actions_started", 0) + 1
            checkpoint()
            step = data["actions_started"]
            say("tool", f"{step:>2}. {_describe(action)}")
            if action.tool == "plan":
                say("plan", action.value)
            elif action.tool != "edit" and action.value.strip():
                say("agent", action.value)
            try:
                result = w(action)
            except (KeyError, ValueError) as exc:
                say("rejected", str(exc)[:200])
                raise
            if action.tool == "edit":
                say("edit", f"Candidate now changes: {', '.join(w.changes())}")
            elif action.tool == "test":
                say("test", str(result).splitlines()[0] if str(result) else "")
            return result

        decision = decide(goal, model, execute, secrets, limit=limit)
        say("agent", decision.summary)
        data.update(trace=decision.trace, summary=decision.summary, changed=w.changes())
        if data["changed"]:
            patch = w.patch()
            sanitized = clean(patch, secrets)
            (folder / "candidate.patch").write_bytes(sanitized.encode())
            if sanitized != patch:
                return finish("needs_review", "Sensitive material was redacted from the diff.")
        if decision.end != "finish":
            return finish(
                "failed" if decision.end == "provider" else "needs_review",
                "Agent stopped: " + decision.end,
            )
        say("info", "Independent verification")
        proof = verify(w, before, oracle)
        data["checks"] = proof.evidence
        for line in proof.evidence:
            say("check", line)
        if digest != _evidence(cfg)[3]:
            return finish("needs_review", "Contract evidence changed during this job.")
        return finish("verified" if proof.ok else "needs_review", proof.reason)
    except KeyboardInterrupt:
        return finish("cancelled", "Cancelled by operator")
    except Exception as exc:
        return finish("blocked", "Agent could not continue: " + type(exc).__name__)
