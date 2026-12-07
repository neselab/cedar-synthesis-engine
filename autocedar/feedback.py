"""Feedback rounds: problems found at the end of a run go back to the step that made them.

Floors, ceilings and Stage 3 check the policy against the plan; only the
policy audit checks the plan against the document. Before these rounds, both
ended the run: a slice whose conditions contradict each other stopped it
before synthesis, and the audit was a separate command. Each round now takes
the run's last session and:

- when a slice's conditions contradict each other (or can raise an error
  together), sends the conditions that cause it back to the writer, with no
  model call;
- otherwise, when the run produced a policy, has it audited by a model of
  another family than the session's reviewer (``policy_audit``), and stops
  when the audit approves;

then applies the findings to a copy of the session (``apply_audit``) and
resumes it, which rewrites the reopened conditions and builds the policy
again. Every round's findings stay with the session, so the next audit
checks each one again.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from autocedar.persistence import write_json
from autocedar.policy_audit import AuditFinding, PolicyAuditResponse, apply_audit, run_audit


def _read(path: Path, default: Any) -> Any:
    return json.loads(path.read_text()) if path.exists() else default


def has_policy(session: Path) -> bool:
    return any((session / d / "candidate.cedar").exists() for d in ("harness_runs/scenario", "scenario"))


def slice_problem_findings(session: Path) -> PolicyAuditResponse | None:
    """The run's slice contradictions as audit findings that name their conditions, or None."""
    record = _read(session / "stage2" / "derived_boundaries.json", {})
    findings = [
        AuditFinding(kind="wrong_condition", atom_names=p["atoms"], detail=(
            f"{p['detail']} Together with the other conditions of their slice, no request can be "
            "allowed (or the slice can raise an error). Encode what the sentence requires so that "
            "a request the document allows can meet every condition of its way."
        ))
        for p in record.get("slice_problems") or []
        if p.get("atoms") and p.get("kind") in {"contradiction", "runtime_error"}
    ]
    if not findings:
        return None
    return PolicyAuditResponse(decision="reject", reason="Slices whose conditions cannot all hold.",
                               findings=findings)


def run_feedback_rounds(
    session: Path,
    *,
    rounds: int,
    out_dir: Path,
    resume: Callable[[Path, Path], Any],
    audit_llm: Callable[[], Any] | None,
    log: Callable[[str], None] = print,
) -> tuple[Path, list[dict[str, Any]]]:
    """Run up to ``rounds`` feedback rounds from ``session``; return the last session and the history.

    After the last round's resume, one more check runs without a fix, so the
    history ends with the verdict on the final policy.

    ``resume(patched, out)`` resumes a patched session copy into ``out`` and
    returns the pipeline result; ``audit_llm()`` returns the auditor's client
    (built on first use), or None when no audit should run.
    """
    current = Path(session)
    history: list[dict[str, Any]] = []
    for r in range(1, rounds + 2):
        final_check = r > rounds
        audit = slice_problem_findings(current)
        source = "slice check"
        if audit is None:
            if not has_policy(current):
                history.append({"round": r, "stopped": "the run made no policy and named no conditions to fix"})
                break
            llm = audit_llm() if audit_llm is not None else None
            if llm is None:
                history.append({"round": r, "stopped": "no auditor"})
                break
            source = "audit"
            audit = run_audit(llm, current)
            if audit.decision == "approve":
                history.append({"round": r, "source": source, "decision": "approve", "reason": audit.reason})
                log(f"feedback round {r}: the audit approves the policy: {audit.reason}")
                break
        if final_check:
            history.append({"round": r, "source": source, "decision": audit.decision, "reason": audit.reason,
                            "open_findings": [f.model_dump() for f in audit.findings],
                            "stopped": "round limit reached"})
            log(f"feedback: round limit reached; the last check still finds {len(audit.findings)} problem(s)")
            break
        # Round numbers stay unique within the session: they name new scopes and slices.
        number = len(_read(current / "stage0" / "intent_map.json", {}).get("policy_audits", [])) + 1
        patched = out_dir / f"round{r}" / "patched"
        report = apply_audit(current, audit, patched, round_number=number)
        log(f"feedback round {r} ({source}): {audit.reason}")
        for f in report["applied"]:
            log(f"  applied {f['kind']}: {', '.join(f.get('atom_names') or []) or f.get('node_id') or f.get('action')}"
                f" | {' '.join(f['detail'].split())[:200]}")
        for f in report["not_applied"]:
            log(f"  not applied {f['kind']} ({f['why']}): {' '.join(f['detail'].split())[:200]}")
        entry = {"round": r, "source": source, "decision": audit.decision,
                 "applied": len(report["applied"]), "not_applied": len(report["not_applied"]),
                 "revoked": report["revoked_atoms"], "reopened": report["reopened_source_ids"]}
        if not report["applied"]:
            entry["stopped"] = "no finding could be applied"
            history.append(entry)
            break
        result = resume(patched, out_dir / f"round{r}" / "resumed")
        current = Path(result.session_dir)
        entry["session"] = str(current)
        entry["policy"] = has_policy(current)
        entry["notes"] = list(getattr(result, "notes", []) or [])
        history.append(entry)
        write_json(out_dir / "feedback.json", {"final_session": str(current), "rounds": history})
    write_json(out_dir / "feedback.json", {"final_session": str(current), "rounds": history})
    return current, history
