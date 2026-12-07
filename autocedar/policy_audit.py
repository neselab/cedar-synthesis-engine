"""Whole-policy audit: the final policy against the document.

Every earlier review sees one piece: a schema field, the intent map, one
condition for one scope. Stage 3 then proves that the policy matches the plan,
not that the plan matches the document. So a condition that misreads its
sentence, or a requirement the map never held, reaches the policy with every
check passing.

The audit reads the document, the schema, the final policy, the map, and the
approved conditions together, and names what disagrees. ``apply_audit`` turns
the findings into reviewed state for ``autocedar resume``:

- ``wrong_condition``: the named condition atoms lose their approval, a
  rejection with the audit's reason is recorded (the writer sees it), and
  their source sentences are reopened, so Stage 2 writes them again;
- ``missing_requirement``: the sentence joins the map as a condition, so Stage
  2 encodes it;
- ``missing_scope``: a request the document allows that no scope covers joins
  the map as a new scope with one slice; on resume its action goes through the
  reviewed schema repair, and the permissions question is asked for it;
- ``other``: recorded only.

The audit is model review, not human approval.
"""

from __future__ import annotations

import json
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from autocedar.cedar_text import policy_conditions
from autocedar.intent_map import IntentMap, MapScope, MapSentence, MapSlice
from autocedar.source_doc import compile_source_document, document_outline, source_ids_from_text


class AuditFinding(BaseModel):
    kind: Literal["wrong_condition", "missing_requirement", "missing_scope", "reslice_scope", "other"]
    atom_names: list[str] = Field(default_factory=list)
    node_id: str = ""
    # missing_scope: the request the document allows that no scope covers, and
    # the sentences that are its conditions (one way to be allowed).
    scope_id: str = ""  # reslice_scope: the existing scope whose ways (slices) are wrong
    principal_type: str = ""
    action: str = ""
    resource_type: str = ""
    node_ids: list[str] = Field(default_factory=list)
    # missing_scope: when the operation is allowed in more than one way, each
    # group of sentences is one way (one slice); without groups, node_ids is one.
    slice_groups: list[list[str]] = Field(default_factory=list)
    slice_ids: list[str] = Field(default_factory=list)
    restricts_scope_ids: list[str] = Field(default_factory=list)
    quote: str = ""
    detail: str


class PolicyAuditResponse(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str
    findings: list[AuditFinding] = Field(default_factory=list)


_FAMILY_PROVIDER = {"claude": "claude-cli", "gpt": "codex"}


def model_family(provider: str, model: str = "") -> str:
    """'claude', 'gpt', or the provider itself: the family whose blind spots a model shares."""
    text = f"{provider}:{model}".lower()
    if "claude" in text or "anthropic" in text or any(m in text for m in ("opus", "sonnet", "haiku")):
        return "claude"
    if any(m in text for m in ("codex", "openai", "gpt")):
        return "gpt"
    return provider or "unknown"


def writer_families(session: Path) -> set[str]:
    """Families of the models that reviewed the session's conditions (the writer's, unless overridden)."""
    decisions = _read(session / "stage2" / "decisions.json", [])
    found = set()
    for d in decisions:
        reviewer = (d.get("edit_delta") or {}).get("review_model") or ""
        if reviewer:
            provider, _, model = reviewer.partition(":")
            found.add(model_family(provider, model))
    return found


def other_family_provider(families: set[str]) -> str | None:
    """A provider of a family the session did not use, when exactly one family wrote it."""
    if len(families) != 1:
        return None
    (family,) = families
    return next((p for f, p in _FAMILY_PROVIDER.items() if f != family), None)


def _read(path: Path, default: Any) -> Any:
    return json.loads(path.read_text()) if path.exists() else default


def session_parts(session: Path) -> dict[str, Any]:
    """What the auditor reads, from one finished session."""
    spec = next(iter(sorted((session / "input").glob("*")))).read_text()
    scenario = next((d for d in (session / "harness_runs" / "scenario", session / "scenario")
                     if (d / "candidate.cedar").exists()), session / "harness_runs" / "scenario")
    # A run stopped before synthesis (slice contradictions) has no policy yet.
    policy = (scenario / "candidate.cedar").read_text() if (scenario / "candidate.cedar").exists() else ""
    record = _read(session / "stage0" / "intent_map.json", {})
    imap = IntentMap.from_dict(record["map"])
    checkpoint = _read(session / "stage2" / "checkpoint.json", {})
    # The schema the policy was checked against: the scenario's copy, else the
    # last one Stage 2 used, else the Stage 1 result.
    if (scenario / "schema.cedarschema").exists():
        schema = (scenario / "schema.cedarschema").read_text()
    else:
        schema = checkpoint.get("schema_text") or (session / "stage1" / "final_schema.cedarschema").read_text()
    approved = checkpoint.get("approved_atoms") or _read(session / "stage2" / "approved_atoms.json", [])
    dropped = _read(session / "stage2" / "dropped_requirements.json", [])
    left_out = []
    for r in record.get("rounds", []):
        left_out += r.get("left_out") or []
    return {"spec": spec, "schema": schema, "policy": policy, "map": imap, "approved": approved,
            "dropped": dropped, "left_out": left_out, "earlier_audits": record.get("policy_audits", [])}


def audit_turn(parts: dict[str, Any]) -> str:
    imap: IntentMap = parts["map"]
    by_scope: dict[tuple, list[str]] = defaultdict(list)
    for atom in parts["approved"]:
        if atom.get("constraint_type") != "condition":
            continue
        try:
            cond = " ".join(policy_conditions(atom.get("reference_cedar", "")).split()) or "(no condition)"
        except ValueError:
            cond = " ".join(atom.get("reference_cedar", "").split())
        src = ", ".join(source_ids_from_text(atom.get("source_excerpt", "")))
        key = (atom.get("action"), tuple(atom.get("principal_types") or []), tuple(atom.get("resource_types") or []))
        by_scope[key].append(f"  - {atom['name']} [{src}]: {cond}")
    lines = ["Cedar schema:", "```", parts["schema"].strip(), "```", "", "Final policy:", "```",
             parts["policy"].strip(), "```", "", "Intent map:"]
    for scope in imap.scopes:
        lines.append(f"- scope {scope.id}: {scope.principal_type} / {scope.action} / {scope.resource_type}"
                     " (its slices are ORed; the sentences of one slice are ANDed)")
        for sl in [s for s in imap.slices if s.scope_id == scope.id]:
            members = [x.node_id for x in imap.sentences if sl.id in x.slice_ids]
            lines.append(f"    - slice {sl.id}: {', '.join(members) or 'no sentences'}")
        restricts = [x.node_id for x in imap.sentences if scope.id in x.restricts_scope_ids]
        if restricts:
            lines.append(f"    - restricts every request: {', '.join(restricts)}")
        if not any(s.scope_id == scope.id for s in imap.slices):
            lines.append("    - no slices: never allowed")
    lines += ["", "Approved conditions by scope (atom name [source node]: condition):"]
    for (action, principals, resources), items in sorted(by_scope.items()):
        lines.append(f"{'/'.join(principals)} / {action} / {'/'.join(resources)}:")
        lines += items
    if parts["left_out"] or parts["dropped"]:
        lines += ["", "Left out by the run:"]
        lines += [f"- {n}: left out after a schema refusal" for n in parts["left_out"]]
        lines += [f"- {d.get('node_id')}: {d.get('effect')} ({d.get('reason', '')[:160]})" for d in parts["dropped"]]
    earlier = [(a.get("round"), f) for a in parts.get("earlier_audits", []) for f in a.get("findings", [])]
    if earlier:
        lines += ["", "Findings of earlier audit rounds (the run has tried to fix each one). Check each: if the "
                  "final policy still has the problem, report it again, saying what is still wrong; do not "
                  "approve a policy that still has an earlier finding's problem:"]
        for rnd, f in earlier:
            target = ", ".join(f.get("atom_names") or []) or f.get("node_id") or f.get("action", "")
            lines.append(f"- round {rnd}, {f.get('kind')} ({target}): {' '.join(f.get('detail', '').split())[:400]}")
    lines += ["", "Audit the final policy against the document."]
    return "\n".join(lines)


def run_audit(llm: Any, session: Path) -> PolicyAuditResponse:
    from autocedar.llm import _load_prompt

    parts = session_parts(session)
    outline = document_outline(compile_source_document(parts["spec"]))
    response = llm._call_parse(
        system_prompt=_load_prompt("policy_audit.md"),
        spec_text=outline,
        user_turn=audit_turn(parts),
        output_format=PolicyAuditResponse,
    )
    return response.parsed_output


def apply_audit(session: Path, audit: PolicyAuditResponse, patched: Path, *, round_number: int = 1) -> dict[str, Any]:
    """Copy ``session`` to ``patched`` with the findings applied, ready for ``autocedar resume``."""
    if patched.exists():
        shutil.rmtree(patched)
    shutil.copytree(session, patched)
    parts = session_parts(patched)
    doc = compile_source_document(parts["spec"])
    node_ids = {n.id for n in doc.nodes}
    approved_names = {a["name"] for a in parts["approved"]}
    applied: list[dict[str, Any]] = []
    not_applied: list[dict[str, Any]] = []

    revoke: dict[str, str] = {}
    sources = {a["name"]: source_ids_from_text(a.get("source_excerpt", "")) for a in parts["approved"]}
    notes: list[dict[str, Any]] = []
    for f in audit.findings:
        if f.kind == "wrong_condition":
            names = [n for n in f.atom_names if n in approved_names]
            if names:
                for n in names:
                    revoke[n] = f"Policy audit (round {round_number}): {f.detail}"
                applied.append(f.model_dump())
            else:
                not_applied.append(f.model_dump() | {"why": "no approved condition with these names"})

    ckpt_path = patched / "stage2" / "checkpoint.json"
    ckpt = _read(ckpt_path, {})
    reopened: set[str] = set()
    record_path = patched / "stage0" / "intent_map.json"
    record = _read(record_path, {})
    imap = IntentMap.from_dict(record["map"])
    for f in audit.findings:
        if f.kind != "missing_requirement":
            continue
        # A sentence already in the map gains the named slices and scopes; it
        # never loses the ones it has.
        current = next((x for x in imap.sentences if x.node_id == f.node_id and x.kind == "condition"), None)
        slice_ids = list(dict.fromkeys((current.slice_ids if current else []) + f.slice_ids))
        scope_ids = list(dict.fromkeys((current.restricts_scope_ids if current else []) + f.restricts_scope_ids))
        problem = imap.apply_objection({"kind": "add_condition", "node_id": f.node_id, "slice_ids": slice_ids,
                                        "restricts_scope_ids": scope_ids}, node_ids)
        if problem:
            not_applied.append(f.model_dump() | {"why": problem})
        else:
            reopened.add(f.node_id)
            applied.append(f.model_dump())
            # Approved conditions of this sentence for the named scopes do not
            # enforce it as the audit reads it: they lose their approval, so the
            # rewrite replaces them instead of standing beside them.
            named = set(f.restricts_scope_ids) | {sl.scope_id for sl in imap.slices if sl.id in f.slice_ids}
            scopes = {sc.id: sc for sc in imap.scopes}
            for atom in parts["approved"]:
                if f.node_id not in sources.get(atom["name"], []) or atom["name"] in revoke:
                    continue
                if any(atom.get("action") == scopes[sid].action
                       and scopes[sid].principal_type in (atom.get("principal_types") or [])
                       and scopes[sid].resource_type in (atom.get("resource_types") or [])
                       for sid in named if sid in scopes):
                    revoke[atom["name"]] = f"Policy audit (round {round_number}): {f.detail}"
            notes.append({"atom_name": f"policy_audit:{f.node_id}", "action": "reject",
                          "reason": f"Policy audit (round {round_number}): the final policy does not enforce this "
                                    f"requirement. {f.detail}",
                          "edit_delta": {"review_channel": "model", "policy_audit": True, "source_ids": [f.node_id]},
                          "intent_acknowledged_by_user": False, "symbolic_verified": False})
    for k, f in enumerate(audit.findings):
        if f.kind != "missing_scope":
            continue
        groups = [[n for n in g if n in node_ids] for g in (f.slice_groups or [f.node_ids])]
        groups = [g for g in groups if g]
        if not (f.principal_type and f.action and f.resource_type and groups):
            not_applied.append(f.model_dump() | {"why": "a missing scope needs its types, action and sentences"})
            continue
        scope_id = f"sc_audit{round_number}_{k}"
        imap.scopes.append(MapScope(scope_id, f.action, f.principal_type, f.resource_type, None, f.detail[:120]))
        nodes = []
        for g_index, group in enumerate(groups):
            # Each group is one way to be allowed: its own slice (slices are ORed).
            slice_id = f"sl_audit{round_number}_{k}_{g_index}"
            imap.slices.append(MapSlice(slice_id, scope_id, f.detail[:120]))
            for n in group:
                current = next((x for x in imap.sentences if x.node_id == n), None)
                if current is None:
                    imap.sentences.append(MapSentence(n, "condition", [slice_id]))
                else:
                    current.kind = "condition"
                    current.slice_ids = list(dict.fromkeys(current.slice_ids + [slice_id]))
                nodes.append(n)
                reopened.add(n)
            notes.append({"atom_name": f"policy_audit:{n}", "action": "reject",
                          "reason": f"Policy audit (round {round_number}): this sentence is a condition of the new "
                                    f"scope {f.principal_type} / {f.action} / {f.resource_type}. {f.detail}",
                          "edit_delta": {"review_channel": "model", "policy_audit": True, "source_ids": [n]},
                          "intent_acknowledged_by_user": False, "symbolic_verified": False})
        applied.append(f.model_dump())
    for f in audit.findings:
        if f.kind != "reslice_scope":
            continue
        scope = next((sc for sc in imap.scopes if sc.id == f.scope_id), None)
        groups = [[n for n in g if n in node_ids] for g in f.slice_groups]
        groups = [g for g in groups if g]
        if scope is None or not groups:
            not_applied.append(f.model_dump() | {"why": "a reslice needs an existing scope id and its groups"})
            continue
        # The scope's ways are rebuilt from the groups. Approved conditions stay:
        # each belongs to a sentence and a scope, not to a slice.
        in_map = {x.node_id for x in imap.sentences}
        reopened.update(n for g in groups for n in g if n not in in_map)
        orphaned = imap.reslice(scope.id, groups, prefix=f"sl_reslice{round_number}", summary=f.detail)
        applied.append(f.model_dump() | {"left_the_map": orphaned})
    for f in audit.findings:
        if f.kind == "other":
            not_applied.append(f.model_dump() | {"why": "needs the mapper or a schema change"})
    record["map"] = imap.to_dict()
    record.setdefault("policy_audits", []).append({"round": round_number, "decision": audit.decision,
                                                   "reason": audit.reason,
                                                   "findings": [f.model_dump() for f in audit.findings]})
    record_path.write_text(json.dumps(record, indent=2))

    if revoke:
        kept = []
        for atom in ckpt.get("approved_atoms") or parts["approved"]:
            if atom["name"] in revoke:
                reopened.update(source_ids_from_text(atom.get("source_excerpt", "")))
            else:
                kept.append(atom)
        ckpt["approved_atoms"] = kept
        decisions = ckpt.get("decisions") or _read(patched / "stage2" / "decisions.json", [])
        for name, reason in revoke.items():
            decisions.append({"atom_name": name, "action": "reject", "reason": reason,
                              "edit_delta": {"review_channel": "model", "policy_audit": True,
                                             "source_ids": sources.get(name, [])},
                              "intent_acknowledged_by_user": False, "symbolic_verified": True})
        ckpt["decisions"] = decisions
        (patched / "stage2" / "approved_atoms.json").write_text(json.dumps(kept, indent=2))
        (patched / "stage2" / "decisions.json").write_text(json.dumps(decisions, indent=2))

    if notes:
        decisions = ckpt.get("decisions") or _read(patched / "stage2" / "decisions.json", [])
        decisions.extend(notes)
        ckpt["decisions"] = decisions
        (patched / "stage2" / "decisions.json").write_text(json.dumps(decisions, indent=2))
    if reopened:
        ckpt["completed_source_ids"] = [i for i in ckpt.get("completed_source_ids", []) if i not in reopened]
        ckpt["active_source_id"] = None
        ckpt["pending_properties"] = []
        ledger_path = patched / "stage0" / "coverage_ledger.json"
        ledger = _read(ledger_path, {})
        if ledger:
            ledger["completed_property_node_ids"] = [
                i for i in ledger.get("completed_property_node_ids", []) if i not in reopened]
            ledger_path.write_text(json.dumps(ledger, indent=2))
    if ckpt:
        ckpt_path.write_text(json.dumps(ckpt, indent=2))

    report = {"round": round_number, "decision": audit.decision, "reason": audit.reason,
              "applied": applied, "not_applied": not_applied, "reopened_source_ids": sorted(reopened),
              "revoked_atoms": sorted(revoke)}
    audit_dir = patched / "audit"
    audit_dir.mkdir(exist_ok=True)
    (audit_dir / f"round{round_number}.json").write_text(json.dumps(report, indent=2))
    return report
