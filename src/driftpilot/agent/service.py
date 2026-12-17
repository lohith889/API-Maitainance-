"""One incident in, one review bundle out. No checkout mutations."""

import hashlib
import json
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


def run(cfg, *, model=None, box=None, oracle=None, key="", limit=24):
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
            "The original checkout was not patched. Discard the candidate to roll back.",
        ]
        if data["changed"]:
            lines.append("Review candidate.patch before applying it. It may be unverified.")
        (folder / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")
        checkpoint()
        return path

    try:
        snap = Snapshot.read(cfg.config_dir)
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
        before = box.test(snap.files)
        data["checks"].append(f"Original suite: {before.status} ({before.count})")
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

        def execute(action):
            data["last_tool"] = action.tool
            data["actions_started"] = data.get("actions_started", 0) + 1
            checkpoint()
            return w(action)

        decision = decide(goal, model, execute, secrets, limit=limit)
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
        proof = verify(w, before, oracle)
        data["checks"] = proof.evidence
        if digest != _evidence(cfg)[3]:
            return finish("needs_review", "Contract evidence changed during this job.")
        return finish("verified" if proof.ok else "needs_review", proof.reason)
    except KeyboardInterrupt:
        return finish("cancelled", "Cancelled by operator")
    except Exception as exc:
        return finish("blocked", "Agent could not continue: " + type(exc).__name__)
