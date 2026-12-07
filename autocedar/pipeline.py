"""End-to-end HITL authoring pipeline orchestration.

The pipeline runs Stage 1 schema atomization, Stage 2 property atomization,
per-atom HITL review, symbolic consistency checks, Stage 3 synthesis, and
atom-to-policy traceback. Public CLI/TUI callers inject LLM-backed proposers,
the interactive review loop, and the packaged v1 CEGIS harness adapter.

Tests may still inject stubs, but real authoring calls fail loudly if required
components are missing; they never silently produce placeholder policies.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from autocedar.atoms import (
    ActionAtom,
    AttributeAtom,
    EntityAtom,
    PropertyAtom,
    SchemaDraft,
    TypeAliasAtom,
    VerificationPlanDraft,
    from_dict,
    to_dict,
)
from autocedar.corpus import (
    AtomDecision,
    AttributionDecision,
    IterationLog,
    Session,
)
from autocedar.critic import (
    CRITIC_DIMENSIONS,
    CriticScore,
    score_candidate as score_candidate_default,
    stub_llm_scorer,
)
from autocedar.grounding import (
    CEDAR_PATH,
    _check_never_errors,
    _is_symcc_tool_error,
    _run_symcc,
    _states_no_condition,
    symbolic_verify_atom,
)
from autocedar.intent_map import (
    GUARDED_BY_SLICE,
    IntentMap,
    MapObjectionQuestion,
    PermissionsQuestion,
    SliceQuestion,
    atom_fits_scope,
    merge_conditions,
    needs_slice_guard,
    build_condition_packet,
    condition_atom_issue,
    derive_boundary_atoms,
    describe_schema_actions,
    safe_id,
    schema_declarations,
    schema_triples,
    _bare_action,
)
from autocedar.persistence import session_spec, write_json
from autocedar.plan_verification import (
    generate_atom_traceback,
    symbolic_consistency_check,
)
from autocedar.property_elicitor import compile_plan, compile_plan_for_consistency
from autocedar.intent_graph import build_property_intent_graph
from autocedar.schema_atomizer import (
    apply_schema_atoms_to_text,
    cedar_validate_schema,
    compose_and_validate,
)
from autocedar.schema_support import (
    describe_missing_schema_support,
    missing_schema_support,
)
from autocedar.source_doc import (
    attach_source_ids,
    atom_source_ids,
    approved_target_spec,
    build_coverage_ledger,
    build_schema_packets,
    build_source_intent_dag,
    compile_source_document,
    document_outline,
    select_property_packet,
    source_ids_from_text,
)

DEFAULT_MAX_PROPERTY_PROPOSALS = 128
# Rounds to build, check and review the intent map before giving up.
MAP_ROUNDS = 3
# Proposals for one condition before AutoCedar stops and reports it.
MAX_CONDITION_ATTEMPTS = 3
# Noisy mode scales the proposal budget with the document: about one proposal
# and three atom reviews for each of a condition's attempts.
NOISY_PROPOSALS_PER_CONDITION = 12
NO_NEW_FIELD_NOTE = (
    "The schema will not gain the field this atom uses: the schema completion "
    "found the requirement expressible with what the schema declares. Rewrite "
    "the condition with declared attributes only, following entity references "
    "where needed (for example resource.<reference>.<attribute>)."
)
# Requirements per schema-completion request in noisy mode.
SCHEMA_COMPLETION_BATCH = 30


# ---------------------------------------------------------------------------
# Callback type aliases.
# ---------------------------------------------------------------------------

# Stage 1: propose schema atoms from prose. Returns an ordered list.
Stage1AtomT = EntityAtom | AttributeAtom | ActionAtom | TypeAliasAtom
SchemaProposer = Callable[[str], list[Stage1AtomT]]

# Stage 2: propose property atoms from prose + schema + review history.
PropertyProposalResult = Optional[PropertyAtom] | list[PropertyAtom]
PropertyProposer = Callable[
    [str, str, list[PropertyAtom], list[AtomDecision]],
    PropertyProposalResult,
]

# Stage 0.5: map the whole document into scopes, slices and conditions.
# Called with outline=, schema_actions=, feedback=, previous=.
IntentMapper = Callable[..., IntentMap]

# Stage 2 repair: propose one replacement after the user rejects a property atom.
PropertyRepairer = Callable[[str, str, PropertyAtom, str, list[PropertyAtom]], Optional[PropertyAtom]]


@dataclass
class PropertyRepairPlan:
    """Structured control decision for a rejected Stage 2 property atom."""

    action: Literal[
        "repair_current_property",
        "repair_prior_property",
        "repair_schema",
        "reject_current",
        "ask_user_clarification",
    ]
    reason: str
    target_atom: str | None = None
    repair_instruction: str = ""
    schema_gap_summary: str = ""


PropertyRepairPlanner = Callable[
    [str, str, PropertyAtom, AtomDecision, list[PropertyAtom], str, list[str]],
    PropertyRepairPlan,
]

# Stage 1 repair: propose one replacement after the user rejects a schema atom.
SchemaAtomRepairer = Callable[[str, Stage1AtomT, str, list[Stage1AtomT]], Optional[Stage1AtomT]]

# Stage 1 schema text fix: repair a composed schema that cedar validate rejects.
SchemaFixer = Callable[[str, str, str], str]

# Per-atom user review.
AtomReviewer = Callable[[Any], Any]

# Stage 3 synthesis: given a scenario directory, produce candidate.cedar.
# Returns the candidate path. Real implementations wrap eval_harness.
Synthesizer = Callable[[Path], Path]


def _stub_schema_proposer(spec_text: str) -> list[Stage1AtomT]:
    """Test helper: return no Stage 1 atoms."""
    _ = spec_text
    return []


def _stub_property_proposer(
    spec_text: str,
    schema_path: str,
    prior_atoms: list[PropertyAtom],
    prior_decisions: list[AtomDecision],
) -> PropertyProposalResult:
    """Test helper: return no next Stage 2 atom."""
    _ = spec_text, schema_path, prior_atoms, prior_decisions
    return None


def _default_property_repair_plan(
    spec_text: str,
    schema_path: str,
    current_atom: PropertyAtom,
    decision: AtomDecision,
    prior_atoms: list[PropertyAtom],
    schema_text: str,
    symbolic_log: list[str],
) -> PropertyRepairPlan:
    """Fallback for tests that do not inject an LLM planner.

    The real CLI always supplies an LLM-backed planner. This fallback does not
    classify natural-language intent; it preserves the historical unit-test
    contract that a rejected atom is repaired as the current atom.
    """

    _ = spec_text, schema_path, current_atom, prior_atoms, schema_text, symbolic_log
    return PropertyRepairPlan(
        action="repair_current_property",
        reason=decision.reason or "Rejected during HITL property review",
        repair_instruction=decision.reason or "Repair the current property atom.",
    )


def _stub_synthesizer(scenario_dir: Path) -> Path:
    """Test helper: write a known-trivial candidate."""
    candidate = scenario_dir / "candidate.cedar"
    candidate.write_text(
        "// test synthesizer output\n"
        "permit (principal, action, resource);\n",
    )
    return candidate


# ---------------------------------------------------------------------------
# Result object.
# ---------------------------------------------------------------------------

@dataclass
class AuthorResult:
    """Output of ``author``."""

    session_id: str
    session_dir: Path
    candidate_path: Path
    plan: VerificationPlanDraft
    schema_text: str
    final_user_approved: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass
class _ResumeCheckpoint:
    """Hydrated state from an earlier incomplete authoring session."""

    base: Path
    schema_text: str
    schema_atoms: list[Stage1AtomT]
    stage1_attributions: list[AttributionDecision]
    stage1_decisions: list[AtomDecision]
    approved_schema_atoms: list[Stage1AtomT]
    property_atoms: list[PropertyAtom]
    stage2_attributions: list[AttributionDecision]
    stage2_decisions: list[AtomDecision]
    approved_property_atoms: list[PropertyAtom]
    completed_property_node_ids: set[str]
    schema_gaps: list[dict[str, Any]]
    schema_gap_repairs: list[dict[str, Any]]
    verification_logs: dict[str, list[str]]
    reopened_source_node_ids: set[str] = field(default_factory=set)
    pending_properties: list[tuple[PropertyAtom, bool]] = field(default_factory=list)
    active_source_id: str | None = None


def _write_stage0_artifacts(
    session: Session,
    source_doc: Any,
    schema_context_packets: list[Any],
    property_context_packets: list[Any],
    completed_property_node_ids: set[str],
    schema_atoms: list[Any] | None = None,
    property_atoms: list[PropertyAtom] | None = None,
    schema_gaps: list[dict[str, Any]] | None = None,
) -> None:
    """Persist the source-grounded intent DAG and coverage ledger."""
    intent_map = _approved_session_map(session.base)
    session.write_stage0_intent_dag(
        build_source_intent_dag(
            source_doc,
            schema_packets=schema_context_packets,
            property_packets=property_context_packets,
            schema_atoms=schema_atoms or [],
            property_atoms=property_atoms or [],
            schema_gaps=schema_gaps or [],
            intent_map=intent_map,
        ),
    )
    session.write_stage0_coverage_ledger(
        build_coverage_ledger(
            source_doc,
            completed_property_node_ids=completed_property_node_ids,
            schema_packets=schema_context_packets,
            property_packets=property_context_packets,
            frontier_ids=intent_map.condition_node_ids(source_doc) if intent_map else None,
        ),
    )


def _build_reviewed_intent_map(
    *,
    map_intent: IntentMapper,
    source_doc: Any,
    schema_text: str,
    review_atom: AtomReviewer,
    session: Session,
    resume_from: Path | None,
    extend_schema: Callable[[list[tuple[str, str, str]], str], str | None] | None = None,
    schema_can_grow: bool = False,
    map_rounds: int = MAP_ROUNDS,
    noisy: bool = False,
    settle_map: AtomReviewer | None = None,
) -> tuple[IntentMap | None, AtomDecision | None, str]:
    """Map the document, check the map's structure, and have it reviewed.

    Like a LEAP blueprint, the map is the plan every later step follows, so it
    is reviewed before any atom is written. A reviewer names its objections;
    AutoCedar applies the ones it can (moving a condition, reclassifying or
    dropping a sentence, unmarking a scope) and reviews the corrected map
    again. Other objections, a rejection without objections, or a failed
    structure check go back to the mapper, for up to ``map_rounds`` mapper rounds.

    A scope whose action the schema does not declare is a schema gap, as in
    Stage 2: ``extend_schema`` asks for the missing actions through the
    reviewed schema repair, and the same map is checked against the result.
    It returns None when it makes no attempt (no repair budget left). When the
    schema review refuses an action, that decision stands: the scopes that need
    it leave the map, and the map reviewer is told which sentences left and why.

    A map the reviewer still rejects after ``map_rounds`` rounds is never
    used with its objections open. ``settle_map``, a second reviewer
    (normally of another model family), reads the map with the open
    objections once: it approves the map, or names objections, which
    AutoCedar applies when it can. Objections that remain stop the run by
    name, as does the lack of a second reviewer.
    """
    record_path = session.base / "stage0" / "intent_map.json"
    triples = schema_triples(schema_text, cedar_path=CEDAR_PATH)
    outline = document_outline(source_doc)
    if resume_from is not None:
        prior = _read_json(resume_from / "stage0" / "intent_map.json", None)
        usable = prior.get("approved") or (noisy and prior.get("accepted_in_noisy_mode")) if isinstance(prior, dict) else False
        if usable and prior.get("map"):
            resumed = IntentMap.from_dict(prior["map"])
            # A saved map can name actions the schema lacks (a policy audit adds
            # scopes): ask the reviewed schema repair for them, as a new map does.
            missing = resumed.missing_actions(triples)
            if missing and extend_schema is not None:
                extended = extend_schema(missing, _missing_action_reason(resumed, missing, source_doc))
                if extended is not None:
                    triples = schema_triples(extended, cedar_path=CEDAR_PATH)
                still = resumed.missing_actions(triples)
                if still:
                    prior = {**prior, "left_out_on_resume": resumed.drop_scopes(still)}
            if not resumed.structure_errors(source_doc, triples):
                # A saved map can carry scopes whose completeness was never
                # settled (or was cleared to ask again): ask now.
                resumed.outline = outline
                permissions = _settle_unmarked_scopes(resumed, review_atom, per_scope=noisy)
                if permissions is not None:
                    prior = {**prior, "map": resumed.to_dict(), "permissions_complete": permissions}
                write_json(record_path, prior)
                decision = from_dict(AtomDecision, prior["decision"]) if prior.get("decision") else None
                return resumed, decision, ""
    refused: set[tuple[str, str, str]] = set()

    def mapper_actions() -> str:
        text = describe_schema_actions(triples)
        if not schema_can_grow:
            return text
        text += (
            "\n\nThe schema can still gain actions and types. If a requirement needs an "
            "action, principal type, or resource type not listed, give its scope a new "
            "name; AutoCedar adds it to the schema after review."
        )
        if refused:
            text += " The schema review refused these, so leave their sentences out: " + "; ".join(
                f"{a} ({p} to {r})" for p, a, r in sorted(refused)
            )
        return text

    def build_map(**kwargs: Any) -> IntentMap:
        built = map_intent(outline=outline, schema_actions=mapper_actions(), **kwargs)
        # AutoCedar never assumes a list of permissions is incomplete: a scope
        # the map does not mark complete waits for the yes/no question.
        for scope in built.scopes:
            if scope.exhaustive is False:
                scope.exhaustive = None
        built.merge_duplicate_slices()
        return built

    rounds: list[dict[str, Any]] = []
    node_ids = {node.id for node in source_doc.nodes}
    _notify_review_stage(review_atom, "Intent map review", 1)
    intent_map = build_map(feedback="", previous=None)
    mapper_calls = 1
    # Objections AutoCedar applies itself cost a review but no mapper call, so
    # reviews are capped separately from mapper rounds.
    left_out: list[str] = []
    last_reviewed: tuple[IntentMap, AtomDecision] | None = None

    def accept_unapproved(reason: str) -> tuple[IntentMap | None, AtomDecision | None, str]:
        if last_reviewed is None:
            return None, None, reason
        if settle_map is None:
            return None, None, reason + " No second reviewer was available to settle the open objections."
        current_ok = not intent_map.structure_errors(source_doc, triples)
        chosen = intent_map if current_ok else last_reviewed[0]
        open_objections = [
            o.get("detail") or o.get("kind") or ""
            for o in (last_reviewed[1].edit_delta or {}).get("map_objections") or []
        ] or [last_reviewed[1].reason or reason]
        chosen.review_text = (
            chosen.render(source_doc) + _left_out_note(left_out, source_doc)
            + "\n\nAnother reviewer rejected this map, and the mapper did not settle these objections. "
            "Judge each against the document: approve the map if none is a real problem; otherwise "
            "name the ones that are.\n" + "\n".join(f"- {o}" for o in open_objections)
        )
        chosen.outline = outline
        _, decision = _normalize_review_result(chosen, settle_map(chosen))
        decision = _settle_left_out_objections(decision, set(left_out))
        rounds.append({"round": "settle", "map": chosen.to_dict(), "decision": to_dict(decision)})
        if decision.action != "approve":
            applied, remaining = _apply_map_objections(chosen, decision, node_ids)
            rounds[-1].update(objections_applied=applied, objections_for_mapper=remaining)
            errors = chosen.structure_errors(source_doc, triples)
            if remaining or errors or not applied:
                write_json(record_path, {"approved": False, "rounds": rounds})
                left = [o.get("detail") or o.get("kind") for o in remaining] + errors
                return None, None, (
                    "Stopped before atoms: the second reviewer did not settle the intent map: "
                    + "; ".join(str(x) for x in (left or [decision.reason]))[:1500]
                )
        record: dict[str, Any] = {
            "approved": True,
            "settled_by_second_reviewer": True,
            "open_objections": open_objections,
            "map": chosen.to_dict(),
            "decision": to_dict(decision),
            "rounds": rounds,
        }
        chosen.review_text = chosen.render(source_doc)
        chosen.outline = outline
        permissions = _settle_unmarked_scopes(chosen, review_atom, per_scope=noisy)
        if permissions is not None:
            record["map"] = chosen.to_dict()
            record["permissions_complete"] = permissions
        write_json(record_path, record)
        _notify_review_stage_complete(review_atom, "Intent map review", [decision])
        return chosen, decision, ""

    for round_number in range(1, 2 * map_rounds + 1):
        missing = intent_map.missing_actions(triples)
        ask = [t for t in missing if t not in refused]
        if missing and extend_schema is not None:
            extended = extend_schema(ask, _missing_action_reason(intent_map, ask, source_doc)) if ask else None
            if extended is not None:
                triples = schema_triples(extended, cedar_path=CEDAR_PATH)
                refused.update(intent_map.missing_actions(triples))
            elif noisy:
                # No repair is possible (no budget or no schema proposer): the
                # schema stays as it is, so the scopes it lacks leave the map.
                refused.update(missing)
            if extended is not None or not ask or noisy:
                dropped = intent_map.drop_scopes([t for t in missing if t in refused])
                left_out.extend(dropped)
                rounds.append({
                    "round": round_number,
                    "schema_extended_for": [list(t) for t in ask if t not in refused],
                    "schema_refused": [list(t) for t in missing if t in refused],
                    "left_out": dropped,
                })
                write_json(record_path, {"approved": False, "rounds": rounds})
        errors = intent_map.structure_errors(source_doc, triples)
        if errors:
            rounds.append({"round": round_number, "map": intent_map.to_dict(), "structure_errors": errors})
            write_json(record_path, {"approved": False, "rounds": rounds})
            if mapper_calls >= map_rounds:
                return accept_unapproved(
                    "Stopped before atoms: the intent map still fails its structure "
                    f"checks after {map_rounds} rounds: " + "; ".join(errors[:6])
                )
            try:
                intent_map = build_map(
                    feedback="\n".join(f"- {e}" for e in errors),
                    previous=intent_map,
                )
            except Exception as exc:
                if last_reviewed is None:
                    raise
                return accept_unapproved(f"The mapper failed on a revision: {exc}")
            mapper_calls += 1
            continue
        intent_map.review_text = intent_map.render(source_doc) + _left_out_note(left_out, source_doc)
        intent_map.outline = outline
        _, decision = _normalize_review_result(intent_map, review_atom(intent_map))
        decision = _settle_left_out_objections(decision, set(left_out))
        last_reviewed = (IntentMap.from_dict(intent_map.to_dict()), decision)
        rounds.append({"round": round_number, "map": intent_map.to_dict(), "decision": to_dict(decision)})
        if decision.action == "approve":
            record = {
                "approved": True,
                "map": intent_map.to_dict(),
                "decision": to_dict(decision),
                "rounds": rounds,
            }
            permissions = _settle_unmarked_scopes(intent_map, review_atom, per_scope=noisy)
            if permissions is not None:
                record["map"] = intent_map.to_dict()
                record["permissions_complete"] = permissions
            write_json(record_path, record)
            _notify_review_stage_complete(review_atom, "Intent map review", [decision])
            return intent_map, decision, ""
        applied, remaining = _apply_map_objections(intent_map, decision, node_ids)
        rounds[-1].update(objections_applied=applied, objections_for_mapper=remaining)
        write_json(record_path, {"approved": False, "rounds": rounds})
        if applied and not remaining:
            continue
        if mapper_calls >= map_rounds:
            return accept_unapproved(
                f"Stopped before atoms: the intent map was not approved after {map_rounds} "
                f"rounds. Last reason: {decision.reason}"
            )
        feedback = "\n".join(f"- {o.get('detail') or o.get('kind')}" for o in remaining)
        try:
            intent_map = build_map(
                feedback=feedback or decision.reason or "The reviewer rejected the map.",
                previous=intent_map,
            )
        except Exception as exc:
            # The last reviewed map goes to the second reviewer rather than
            # losing the run to one failed revision call (a long map can
            # outlast the deadline).
            if last_reviewed is None:
                raise
            return accept_unapproved(f"The mapper failed on a revision: {exc}")
        mapper_calls += 1
    return accept_unapproved("Stopped before atoms: the intent map was not approved.")


def _missing_action_reason(
    intent_map: IntentMap,
    missing: list[tuple[str, str, str]],
    source_doc: Any,
) -> str:
    """The missing actions, each with the sentences that need it."""
    text = {node.id: node.text for node in source_doc.nodes}
    lines = ["The intent map needs requests that the schema does not declare:"]
    for principal, action, resource in missing:
        node_ids: list[str] = []
        for scope in intent_map.scopes:
            if (scope.principal_type, _bare_action(scope.action), scope.resource_type) != (principal, action, resource):
                continue
            for sl in intent_map.scope_slices(scope.id):
                node_ids.extend(intent_map.slice_conditions(sl.id))
            node_ids.extend(intent_map.restrictions(scope.id))
        quoted = "; ".join(f'"{text[n]}"' for n in dict.fromkeys(node_ids) if n in text)
        lines.append(f"- action {action}, principal {principal}, resource {resource}: {quoted}")
    lines.append("Add each action, and any entity type it needs, so these requirements can be expressed.")
    return "\n".join(lines)


def _schema_refusal_reason(repair_records: list[dict[str, Any]]) -> str:
    """Why the last schema repair produced nothing: the review's reasons, or validation."""
    record = repair_records[-1] if repair_records else {}
    reasons = [
        (d.get("edit_delta") or {}).get("model_review") or d.get("reason") or ""
        for d in record.get("decisions", [])
        if d.get("action") != "approve"
    ]
    reasons = [r for r in reasons if r]
    if reasons:
        return " ".join(reasons)[:1200]
    if record.get("schema_validation"):
        return "The repaired schema did not pass `cedar validate`."
    return "No schema change was proposed."


def _left_out_note(node_ids: list[str], source_doc: Any) -> str:
    if not node_ids:
        return ""
    text = {node.id: node.text for node in source_doc.nodes}
    lines = [
        "",
        "LEFT OUT AFTER SCHEMA REVIEW",
        "The schema review refused to add the actions these sentences need, as "
        "they state no access-control requirement the schema should express. "
        "AutoCedar left them out of the map; do not ask to add them again.",
    ]
    lines += [f"- [{n}] {text.get(n, '')}" for n in dict.fromkeys(node_ids)]
    return "\n" + "\n".join(lines)


def _schema_gap_budget_spent(limit: int | None, used: int) -> bool:
    return limit is not None and used >= limit


def _settle_left_out_objections(decision: AtomDecision, left_out: set[str]) -> AtomDecision:
    """Drop objections that ask again for sentences the schema review left out.

    The schema review's refusal is the decision on those sentences; the map
    review does not reopen it. A rejection whose objections all concern them
    is an approval of the rest of the map.
    """
    objections = (decision.edit_delta or {}).get("map_objections") or []
    if decision.action == "approve" or not objections or not left_out:
        return decision
    settled = [o for o in objections if o.get("node_id") in left_out]
    if not settled:
        return decision
    kept = [o for o in objections if o.get("node_id") not in left_out]
    delta = {**(decision.edit_delta or {}), "map_objections": kept, "settled_by_schema_review": settled}
    if kept:
        return replace(decision, edit_delta=delta)
    return replace(
        decision,
        action="approve",
        reason="Every remaining objection asked again for sentences the schema review left out.",
        edit_delta=delta,
    )


def _apply_map_objections(
    intent_map: IntentMap,
    decision: AtomDecision,
    node_ids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply the objections a map reviewer named; return (applied, left for the mapper)."""
    applied: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    for objection in (decision.edit_delta or {}).get("map_objections") or []:
        problem = intent_map.apply_objection(objection, node_ids)
        if problem:
            remaining.append({**objection, "not_applied": problem})
        else:
            applied.append(objection)
    return applied, remaining


def _settle_unmarked_scopes(
    intent_map: IntentMap, review_atom: AtomReviewer, *, per_scope: bool = False,
) -> dict[str, Any] | None:
    """Ask whether the document lists every permission for the scopes it leaves unmarked.

    AutoCedar does not assume either answer: the reviewer (a person, or the
    model under model review) says yes or no. By default one answer applies to
    every unmarked scope. With ``per_scope`` (noisy mode) each scope is asked
    on its own, since a document of extracted sentences can list every way to
    allow one action and only examples of another.
    """
    unmarked = [scope for scope in intent_map.scopes if scope.exhaustive is None]
    if not unmarked:
        return None
    groups = [[scope] for scope in unmarked] if per_scope else [unmarked]
    answers: list[dict[str, Any]] = []
    batch = getattr(review_atom, "answer_permissions_batch", None)
    if per_scope and len(unmarked) > 1 and callable(batch):
        # A model reviewer answers every scope in one call, each on its own.
        try:
            by_scope = batch(PermissionsQuestion(scopes=unmarked, outline=intent_map.outline))
        except Exception:
            by_scope = {}
        for scope in unmarked:
            decision = by_scope.get(scope.id)
            if decision is None:
                continue
            scope.exhaustive = decision.action == "approve"
            answers.append({
                "complete": scope.exhaustive,
                "answered_by": "model",
                "reason": decision.reason or (decision.edit_delta or {}).get("model_review", ""),
                "scope_ids": [scope.id],
            })
        groups = [[scope] for scope in unmarked if scope.exhaustive is None]
    for group in groups:
        question = PermissionsQuestion(scopes=group, outline=intent_map.outline)
        _, decision = _normalize_review_result(question, review_atom(question))
        complete = decision.action == "approve"
        for scope in group:
            scope.exhaustive = complete
        delta = decision.edit_delta or {}
        answers.append({
            "complete": complete,
            "answered_by": "model" if delta.get("review_channel") == "model" else "person",
            "reason": decision.reason or delta.get("model_review", ""),
            "scope_ids": [scope.id for scope in group],
        })
    if not per_scope:
        return answers[0]
    return {
        "complete": all(a["complete"] for a in answers),
        "answered_by": answers[0]["answered_by"],
        "per_scope": answers,
        "scope_ids": [scope.id for scope in unmarked],
    }


def _approved_session_map(base: Path) -> IntentMap | None:
    record = _read_json(base / "stage0" / "intent_map.json", None)
    if isinstance(record, dict) and record.get("approved") and record.get("map"):
        return IntentMap.from_dict(record["map"])
    return None


def _run_incremental_candidate_check(
    *,
    session: Session,
    records: list[dict[str, Any]],
    synthesize: Synthesizer,
    spec_path: Path,
    schema_text: str,
    plan: VerificationPlanDraft,
    approved_schema_atoms: list[Stage1AtomT],
    score_candidate: Callable[[str], CriticScore],
) -> None:
    """Try an incremental candidate after each approved property update.

    Approved atoms remain the source of truth. This check is only an early
    diagnostic pass so verifier/synthesis failures surface while Stage 2 is
    still collecting intent.
    """
    if not plan.properties:
        return
    record: dict[str, Any] = {
        "approved_property_count": len(plan.properties),
        "passed": False,
        "candidate_path": "",
        "error": "",
    }
    try:
        compiled = compile_plan(plan)
        incremental_dir = session.base / "stage2" / "incremental" / f"after_{len(plan.properties):04d}"
        incremental_dir.mkdir(parents=True, exist_ok=True)
        stage_spec_text = approved_target_spec(
            original_spec_name=spec_path.name,
            schema_atoms=approved_schema_atoms,
            property_atoms=plan.properties,
        )
        scenario_dir = _materialize_scenario_dir(
            session_dir=incremental_dir,
            spec_text=stage_spec_text,
            schema_text=schema_text,
            plan_py=compiled.verification_plan_py,
            references=compiled.references,
        )
        candidate_path = synthesize(scenario_dir)
        candidate_text = candidate_path.read_text()
        record.update(
            {
                "passed": True,
                "candidate_path": str(candidate_path),
                "critic_score": _critic_score_to_dict(score_candidate(candidate_text)),
            },
        )
    except Exception as exc:  # diagnostic only; final synthesis still owns convergence.
        record["error"] = str(exc)
    records.append(record)
    session.write_stage2_incremental_candidates(records)


# ---------------------------------------------------------------------------
# Top-level pipeline.
# ---------------------------------------------------------------------------

def author(
    spec_path: str | Path,
    output_dir: str | Path,
    *,
    session_id: Optional[str] = None,
    propose_schema_atoms: SchemaProposer | None = None,
    repair_schema_atom: SchemaAtomRepairer | None = None,
    fix_schema: SchemaFixer | None = None,
    propose_property_atom: PropertyProposer | None = None,
    plan_property_repair: PropertyRepairPlanner | None = None,
    repair_property_atom: PropertyRepairer | None = None,
    review_atom: AtomReviewer | None = None,
    synthesize: Synthesizer | None = None,
    score_candidate: Callable[[str], CriticScore] = (
        lambda c: score_candidate_default(c, llm=stub_llm_scorer)
    ),
    schema_path_override: Optional[str] = None,
    resume_from: Optional[str | Path] = None,
    run_incremental_checks: bool = False,
    max_property_proposals: int = DEFAULT_MAX_PROPERTY_PROPOSALS,
    max_schema_gap_repairs: int | None = None,
    map_intent: IntentMapper | None = None,
    max_map_rounds: int = MAP_ROUNDS,
    noisy: bool = False,
    settle_map: AtomReviewer | None = None,
    judge_map_objection: AtomReviewer | None = None,
    parallel: int = 1,
) -> AuthorResult:
    """End-to-end Stage-1-through-2.5 pipeline.

    LLM-driven steps are injected as callables so tests can run without a live
    LLM. ``synthesize`` is the integration point with Stage 3, normally
    ``autocedar.harness_adapter.make_harness_synthesizer``.

    ``schema_path_override`` is for tests that need to point at a
    pre-built schema (rather than composing one from atoms via the
    proposer). When set, Stage 1 atom-proposal is skipped and the
    pipeline composes its schema text directly from disk.

    ``map_intent`` turns on the task graph (``autocedar.intent_map``): the
    document is mapped into scopes, slices and conditions, the map is
    reviewed, each condition gets its own atom from map-scoped context, floors
    and ceilings are calculated from the approved conditions, and synthesis
    starts only when every node of the map is solved. Without it, Stage 2 uses
    keyword-selected source nodes as before.

    ``noisy`` is for documents in which some sentences may not be requirements.
    The schema is built once and then fixed, and a requirement that gets no
    approved atom is dropped in the direction that allows less
    (``IntentMap.drop_unsolved``) instead of stopping the run. Every dropped
    requirement and its reason goes to ``stage2/dropped_requirements.json``.

    ``settle_map`` is a second reviewer, normally of another model family: a
    map still rejected after its rounds goes to it once with the open
    objections, and the run stops if they stay open.

    ``judge_map_objection`` judges the condition writer's objections to the
    map; it should not share the writer's model family, which tends to agree
    with the writer. Without it, ``review_atom`` judges them.

    ``parallel`` above 1 writes and reviews the conditions of up to that many
    later requirements ahead, in parallel, on the map path. A prefetched
    answer is used only when its question is exactly the one the loop asks.
    """
    spec_path = Path(spec_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    spec_text = spec_path.read_text()
    if resume_from and session_spec(Path(resume_from)).read_text() != spec_text:
        raise ValueError("The input spec differs from the saved session; start a new authoring session for changed requirements.")
    stage1_checkpoint = _read_json(Path(resume_from) / "stage1" / "checkpoint.json", {}) if resume_from else {}
    stage1_only = bool(resume_from and not (Path(resume_from) / "stage1" / "final_schema.cedarschema").exists())
    if stage1_only and not stage1_checkpoint:
        raise ValueError("This session has no recoverable schema checkpoint.")
    resume_checkpoint = _load_resume_checkpoint(Path(resume_from)) if resume_from and not stage1_only else None
    session_id = session_id or (datetime.datetime.utcnow().strftime("session-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
    session = Session(session_id, output_dir)
    draft: SchemaDraft | None = None
    approved_schema_atoms: list[Stage1AtomT] = []
    approved_schema_names: set[str] = set()
    stage1_decisions_for_approval: list[AtomDecision] = []
    schema_gaps: list[dict[str, Any]] = (
        list(resume_checkpoint.schema_gaps) if resume_checkpoint else []
    )
    schema_gap_repairs: list[dict[str, Any]] = (
        list(resume_checkpoint.schema_gap_repairs) if resume_checkpoint else []
    )
    schema_gap_repair_count = 0
    # Requirements whose schema repair the schema review refused, with its
    # reason: that decision stands, so their atoms are rewritten within the
    # schema instead of asking for the same support again.
    schema_refusals: dict[str, str] = {}
    # Support gaps already repaired once: one that is still missing afterwards
    # is not repaired again, which would loop.
    repaired_support: set[tuple[str, ...]] = set()
    schema_gap_repair_limit = 0 if noisy else max_schema_gap_repairs
    # The map may still ask for actions the schema lacks, in noisy mode too: a
    # scope the document describes must not leave the map only because Stage 1
    # missed its action. The reviewed schema repair decides each request.
    map_schema_gap_limit = max_schema_gap_repairs

    session.write_input_spec(spec_text, filename=spec_path.name)
    if resume_from:
        write_json(session.base / "resumed_from.json", {"session": str(Path(resume_from).resolve())})
        if stage1_checkpoint and not stage1_only:
            write_json(session.base / "stage1" / "checkpoint.json", stage1_checkpoint)
    source_doc = compile_source_document(spec_text)
    session.write_stage0_source_index(source_doc.to_index())
    schema_context_packets = []
    property_context_packets = []
    completed_property_node_ids: set[str] = (
        set(resume_checkpoint.completed_property_node_ids) if resume_checkpoint else set()
    )
    _write_stage0_artifacts(
        session,
        source_doc,
        schema_context_packets,
        property_context_packets,
        completed_property_node_ids,
    )

    if review_atom is None:
        raise ValueError("author() requires a review_atom callback for HITL review")
    if propose_property_atom is None:
        raise ValueError("author() requires a propose_property_atom callback")
    if synthesize is None:
        raise ValueError("author() requires a Stage 3 synthesize callback")
    plan_property_repair = plan_property_repair or _default_property_repair_plan

    # ──── Stage 1: schema atomization ────
    if resume_checkpoint is not None:
        stage1_decisions_for_approval = list(resume_checkpoint.stage1_decisions)
        schema_text = resume_checkpoint.schema_text
        schema_dest = session.base / "stage1" / "final_schema.cedarschema"
        schema_dest.write_text(schema_text)
        schema_path = schema_dest
        schema_ok, schema_error = cedar_validate_schema(schema_dest)
        session.write_stage1_proposed_atoms(resume_checkpoint.schema_atoms)
        session.write_stage1_attribution_decisions(resume_checkpoint.stage1_attributions)
        session.write_stage1_decisions(resume_checkpoint.stage1_decisions)
        session.write_stage1_schema_validation([
            {
                "attempt_number": 1,
                "schema_text": schema_text,
                "validator_passed": schema_ok,
                "validator_error": "" if schema_ok else schema_error,
                "llm_was_called": False,
                "resume_from": str(resume_checkpoint.base),
            },
        ])
        approved_schema_atoms = list(resume_checkpoint.approved_schema_atoms)
        approved_schema_names = {atom.name for atom in approved_schema_atoms}
        draft = _draft_from_approved_schema_atoms(approved_schema_atoms)
        session.write_stage1_5_schema_gaps(schema_gaps)
        session.write_stage1_5_schema_gap_repairs(schema_gap_repairs)
        if not schema_ok:
            session.write_stage1_final_schema(schema_text)
            _write_stage0_artifacts(
                session,
                source_doc,
                schema_context_packets,
                property_context_packets,
                completed_property_node_ids,
            )
            session.flush_transcript()
            return AuthorResult(
                session_id=session_id,
                session_dir=session.base,
                candidate_path=Path(""),
                plan=VerificationPlanDraft(properties=[]),
                schema_text=schema_text,
                final_user_approved=False,
                notes=[
                    "Resumed Stage 1 schema validation failed: "
                    f"{schema_error}",
                ],
            )
    elif schema_path_override:
        schema_text = Path(schema_path_override).read_text()
        # Persist the chosen schema in the session so later stages have
        # a stable on-disk path to point at.
        schema_dest = session.base / "stage1" / "final_schema.cedarschema"
        schema_dest.write_text(schema_text)
        schema_path: Path = schema_dest
        schema_ok, schema_error = cedar_validate_schema(schema_dest)
        session.write_stage1_schema_validation([
            {
                "attempt_number": 1,
                "schema_text": schema_text,
                "validator_passed": schema_ok,
                "validator_error": "" if schema_ok else schema_error,
                "llm_was_called": False,
                "schema_override": True,
            },
        ])
        session.write_stage1_proposed_atoms([])
        session.write_stage1_attribution_decisions([])
        session.write_stage1_decisions([])
        if not schema_ok:
            session.write_stage1_final_schema(schema_text)
            _write_stage0_artifacts(
                session,
                source_doc,
                schema_context_packets,
                property_context_packets,
                completed_property_node_ids,
            )
            session.flush_transcript()
            return AuthorResult(
                session_id=session_id,
                session_dir=session.base,
                candidate_path=Path(""),
                plan=VerificationPlanDraft(properties=[]),
                schema_text=schema_text,
                final_user_approved=False,
                notes=[f"Stage 1 schema validation failed: {schema_error}"],
            )
    else:
        if propose_schema_atoms is None:
            raise ValueError(
                "author() requires propose_schema_atoms when no schema_path_override is supplied",
            )
        schema_atoms = [_load_stage1_atom(item) for item in stage1_checkpoint.get("proposed_atoms", [])]
        attributions = [AttributionDecision(**item) for item in stage1_checkpoint.get("attributions", [])]
        decisions = [AtomDecision(**item) for item in stage1_checkpoint.get("decisions", [])]
        approved_schema_atoms = [_load_stage1_atom(item) for item in stage1_checkpoint.get("approved_atoms", [])]
        approved_schema_names = {atom.name for atom in approved_schema_atoms}
        completed_schema_packets = set(stage1_checkpoint.get("completed_packets", []))
        schema_context_packets = build_schema_packets(source_doc)
        _notify_review_stage(review_atom, "Schema atom review", None)
        draft = _draft_from_approved_schema_atoms(approved_schema_atoms)

        def save_schema_checkpoint(packet_id: str, pending: list[Any]) -> None:
            write_json(session.base / "stage1" / "checkpoint.json", {
                "proposed_atoms": [to_dict(a) for a in schema_atoms],
                "approved_atoms": [to_dict(a) for a in approved_schema_atoms],
                "attributions": [to_dict(a) for a in attributions],
                "decisions": [to_dict(d) for d in decisions],
                "completed_packets": sorted(completed_schema_packets),
                "active_packet": packet_id,
                "pending_atoms": [to_dict(a) for a in pending],
            })

        for packet in schema_context_packets:
            if packet.id in completed_schema_packets:
                continue
            packet.approved_schema_atoms = [atom.name for atom in approved_schema_atoms]
            session.write_stage0_context_packet(packet.id, packet.to_dict())
            packet_text = packet.to_prompt_text()
            if stage1_checkpoint.get("active_packet") == packet.id:
                proposed_atoms = [_load_stage1_atom(item) for item in stage1_checkpoint["pending_atoms"]]
            else:
                save_schema_checkpoint("", [])
                proposed_atoms = [
                    attach_source_ids(atom, packet.node_ids())
                    for atom in propose_schema_atoms(packet_text)
                ]
            _prefetch_reviews(review_atom, [a for a in proposed_atoms if a.name not in approved_schema_names])
            for atom_index, atom in enumerate(proposed_atoms):
                save_schema_checkpoint(packet.id, proposed_atoms[atom_index:])
                schema_atoms.append(atom)
                attributions.append(
                    AttributionDecision(
                        atom_name=atom.name,
                        span_text=atom.source_excerpt,
                        alternatives_considered=packet.node_ids(),
                    ),
                )
                session.write_stage1_proposed_atoms(schema_atoms)
                session.write_stage1_attribution_decisions(attributions)
                if atom.name in approved_schema_names:
                    decisions.append(_duplicate_decision(atom.name, "schema"))
                    session.write_stage1_decisions(decisions)
                    continue
                current_atom = atom
                rejection_history: list[dict[str, str]] = []
                repairs_attempted = 0
                while True:
                    reviewed_atom, decision = _normalize_review_result(
                        current_atom,
                        review_atom(current_atom),
                    )
                    if (
                        decision.action == "reject"
                        and repair_schema_atom is not None
                        and repairs_attempted < 2
                    ):
                        reason = decision.reason or "Rejected during HITL schema review"
                        replacement = repair_schema_atom(
                            packet_text,
                            reviewed_atom,
                            reason,
                            approved_schema_atoms,
                        )
                        rejection_history.append(
                            {
                                "atom_name": reviewed_atom.name,
                                "reason": reason,
                            },
                        )
                        repairs_attempted += 1
                        if replacement is not None:
                            replacement = attach_source_ids(replacement, packet.node_ids())
                            current_atom = replacement
                            continue
                    if rejection_history:
                        decision.edit_delta.setdefault("reject_history", rejection_history)
                        if decision.action == "approve":
                            decision.edit_delta["replaced_after_reject"] = True
                    break
                decisions.append(decision)
                session.write_stage1_decisions(decisions)
                if decision.action != "approve":
                    continue
                if reviewed_atom.name in approved_schema_names:
                    decisions[-1] = _duplicate_decision(reviewed_atom.name, "schema")
                    session.write_stage1_decisions(decisions)
                    continue
                _route_into_schema_draft(reviewed_atom, draft)
                approved_schema_atoms.append(reviewed_atom)
                approved_schema_names.add(reviewed_atom.name)
                save_schema_checkpoint(packet.id, proposed_atoms[atom_index + 1:])
            completed_schema_packets.add(packet.id)
            save_schema_checkpoint("", [])
        if not schema_atoms:
            session.write_stage1_proposed_atoms(schema_atoms)
            session.write_stage1_attribution_decisions(attributions)
        session.write_stage1_decisions(decisions)
        stage1_decisions_for_approval = decisions
        _notify_review_stage_complete(review_atom, "Schema atom review", decisions)
        schema_path = session.base / "stage1" / "final_schema.cedarschema"
        if draft.entities or draft.actions or draft.type_aliases:
            schema_fix_context = approved_target_spec(
                original_spec_name=spec_path.name,
                schema_atoms=approved_schema_atoms,
                property_atoms=[],
            )
            validation = compose_and_validate(
                draft,
                schema_path,
                llm=_SchemaFixAdapter(fix_schema) if fix_schema is not None else None,
                spec_text=schema_fix_context,
            )
            schema_text = validation.schema_text
            session.write_stage1_schema_validation([
                {
                    "attempt_number": attempt.attempt_number,
                    "schema_text": attempt.schema_text,
                    "validator_passed": attempt.validator_passed,
                    "validator_error": attempt.validator_error,
                    "llm_was_called": attempt.llm_was_called,
                    "schema_override": False,
                }
                for attempt in validation.attempts
            ])
            if not validation.succeeded:
                session.write_stage1_final_schema(schema_text)
                _write_stage0_artifacts(
                    session,
                    source_doc,
                    schema_context_packets,
                    property_context_packets,
                    completed_property_node_ids,
                )
                session.flush_transcript()
                last_error = validation.attempts[-1].validator_error if validation.attempts else ""
                return AuthorResult(
                    session_id=session_id,
                    session_dir=session.base,
                    candidate_path=Path(""),
                    plan=VerificationPlanDraft(properties=[]),
                    schema_text=schema_text,
                    final_user_approved=False,
                    notes=[f"Stage 1 schema validation failed: {last_error}"],
                )
        else:
            schema_text = "// empty schema (stub)\n"
            schema_path.write_text(schema_text)
            session.write_stage1_schema_validation([
                {
                    "attempt_number": 1,
                    "schema_text": schema_text,
                    "validator_passed": False,
                    "validator_error": "no approved schema atoms",
                    "llm_was_called": False,
                    "schema_override": False,
                },
            ])
            session.write_stage1_final_schema(schema_text)
            _write_stage0_artifacts(
                session,
                source_doc,
                schema_context_packets,
                property_context_packets,
                completed_property_node_ids,
            )
            session.flush_transcript()
            return AuthorResult(
                session_id=session_id,
                session_dir=session.base,
                candidate_path=Path(""),
                plan=VerificationPlanDraft(properties=[]),
                schema_text=schema_text,
                final_user_approved=False,
                notes=["Stage 1 schema validation failed: no approved schema atoms"],
            )
    session.write_stage1_final_schema(schema_text)
    _notify_schema_ready(review_atom, schema_text)

    # ──── Stage 0.5: intent map (the task graph) ────
    intent_map: IntentMap | None = None
    map_decision: AtomDecision | None = None
    if map_intent is not None:

        def extend_schema_for_map(missing: list[tuple[str, str, str]], reason: str) -> str | None:
            nonlocal schema_text, schema_gap_repair_count
            if propose_schema_atoms is None or _schema_gap_budget_spent(
                map_schema_gap_limit, schema_gap_repair_count
            ):
                return None
            gap = {
                "atom_name": "intent_map",
                "stage": "intent_map",
                "reason": reason,
                "tags": ["intent_map_missing_action"],
                "required_action": "repair_schema_before_map_review",
                "repair_plan": {"action": "repair_schema", "reason": reason, "repair_instruction": reason},
                "missing_actions": [list(t) for t in missing],
            }
            schema_gaps.append(gap)
            session.write_stage1_5_schema_gaps(schema_gaps)
            repaired = _repair_schema_gap_and_validate(
                spec_text=spec_text,
                schema_text=schema_text,
                schema_path=schema_path,
                gap=gap,
                session=session,
                review_atom=review_atom,
                propose_schema_atoms=propose_schema_atoms,
                fix_schema=fix_schema,
                draft=draft,
                approved_schema_atoms=approved_schema_atoms,
                approved_schema_names=approved_schema_names,
                repair_records=schema_gap_repairs,
            )
            if repaired is not None:
                schema_text = repaired
                schema_gap_repair_count += 1
                _notify_schema_ready(review_atom, schema_text)
            return schema_text

        intent_map, map_decision, map_note = _build_reviewed_intent_map(
            map_intent=map_intent,
            source_doc=source_doc,
            schema_text=schema_text,
            review_atom=review_atom,
            session=session,
            resume_from=Path(resume_from) if resume_from else None,
            extend_schema=extend_schema_for_map,
            schema_can_grow=propose_schema_atoms is not None
            and not _schema_gap_budget_spent(map_schema_gap_limit, schema_gap_repair_count),
            map_rounds=max_map_rounds,
            noisy=noisy,
            settle_map=settle_map,
        )
        if intent_map is None:
            _write_stage0_artifacts(
                session,
                source_doc,
                schema_context_packets,
                property_context_packets,
                completed_property_node_ids,
                schema_atoms=approved_schema_atoms,
            )
            session.flush_transcript()
            return AuthorResult(
                session_id=session_id,
                session_dir=session.base,
                candidate_path=Path(""),
                plan=VerificationPlanDraft(properties=[]),
                schema_text=schema_text,
                final_user_approved=False,
                notes=[map_note],
            )

    if noisy and intent_map is not None and propose_schema_atoms is not None:
        if resume_from:
            # A resumed session keeps the completion it already ran.
            for name in ("schema_completion.json", "schema_completion_late.json"):
                prior_record = _read_json(Path(resume_from) / "stage1_5" / name, None)
                if prior_record is not None and not (session.base / "stage1_5" / name).exists():
                    write_json(session.base / "stage1_5" / name, prior_record)
        completed_schema = _complete_schema_for_map(
            intent_map=intent_map,
            source_doc=source_doc,
            spec_text=spec_text,
            schema_text=schema_text,
            schema_path=schema_path,
            session=session,
            review_atom=review_atom,
            propose_schema_atoms=propose_schema_atoms,
        )
        if completed_schema != schema_text:
            schema_text = completed_schema
            _notify_schema_ready(review_atom, schema_text)

    # ──── Stage 2: property elicitation ────
    # Stage 2 is intentionally clocked by HITL review: ask for one property
    # atom, verify it, let the human approve/edit/reject it, then pass that
    # review history into the next proposal.
    prop_atoms: list[PropertyAtom] = (
        list(resume_checkpoint.property_atoms) if resume_checkpoint else []
    )
    attributions2: list[AttributionDecision] = (
        list(resume_checkpoint.stage2_attributions) if resume_checkpoint else []
    )
    decisions2: list[AtomDecision] = (
        list(resume_checkpoint.stage2_decisions) if resume_checkpoint else []
    )
    plan = VerificationPlanDraft(
        properties=list(resume_checkpoint.approved_property_atoms)
        if resume_checkpoint
        else [],
    )
    verification_logs: dict[str, list[str]] = (
        dict(resume_checkpoint.verification_logs) if resume_checkpoint else {}
    )
    repair_plans: list[dict[str, Any]] = []
    incremental_candidates: list[dict[str, Any]] = []
    approved_property_names: set[str] = set()
    if resume_checkpoint is not None:
        approved_property_names = {atom.name for atom in plan.properties}
        session.write_stage2_proposed_atoms(prop_atoms)
        session.write_stage2_approved_atoms(plan.properties)
        session.write_stage2_attribution_decisions(attributions2)
        session.write_stage2_decisions(decisions2)
        session.write_stage2_symbolic_verification_logs(verification_logs)
    if intent_map is not None:
        # The map's conditions are the requirement frontier, in document order.
        property_frontier_nodes = [
            source_doc.by_id[node_id] for node_id in intent_map.condition_node_ids(source_doc)
            if intent_map.scopes_for_node(node_id)
        ]
    else:
        property_frontier_nodes = source_doc.authorization_nodes()
    frontier_ids = [node.id for node in property_frontier_nodes]
    if noisy:
        max_property_proposals = max(
            max_property_proposals, NOISY_PROPOSALS_PER_CONDITION * len(property_frontier_nodes),
        )
    unresolved_node_ids: set[str] = set()
    node_attempts: dict[str, int] = {}
    late_completion_tried: set[str] = set()
    node_decision_start: dict[str, int] = {}
    writer_objections_left = MAX_WRITER_OBJECTIONS
    writer_objection_counts: dict[str, int] = {}
    prefetcher = (
        _ConditionPrefetcher(parallel, propose_property_atom, review_atom, schema_path,
                             session.base / "stage2" / "slice_safety_prefetch")
        if parallel > 1 and intent_map is not None and propose_property_atom is not None
        else None
    )

    def packet_for(node: Any, step: int) -> Any:
        if intent_map is not None:
            return build_condition_packet(source_doc, intent_map, node, plan.properties, step)
        packet = select_property_packet(
            source_doc,
            node,
            approved_schema_atoms=approved_schema_atoms,
            approved_property_atoms=plan.properties,
            prior_decisions=decisions2,
        )
        packet.id = f"{packet.id}.step{step:04d}"
        return packet

    def give_up_on_node(node: Any, reason: str) -> None:
        unresolved_node_ids.add(node.id)
        decisions2.append(AtomDecision(
            atom_name=f"unresolved_{node.id}",
            action="reject",
            reason=reason,
            edit_delta={"stage": "stage2_condition_unresolved", "source_node_ids": [node.id]},
        ))
        session.write_stage2_decisions(decisions2)

    property_frontier_total = len(property_frontier_nodes)
    property_frontier_index = {
        node.id: index for index, node in enumerate(property_frontier_nodes, start=1)
    }
    active_property_node = next((node for node in property_frontier_nodes
                                 if resume_checkpoint and node.id == resume_checkpoint.active_source_id), None)
    active_packet = None
    active_spec_text = ""
    pending_property_atoms = list(resume_checkpoint.pending_properties) if resume_checkpoint else []
    if active_property_node is not None:
        active_packet = packet_for(active_property_node, 1)
        active_spec_text = active_packet.to_prompt_text(include_review_context=False)

    def save_property_checkpoint(retry_atom: PropertyAtom | None = None,
                                 pending_decision: AtomDecision | None = None) -> None:
        # One atomic snapshot binds reviewed encodings, decisions, schema and
        # frontier together. Per-stage corpus files remain available for inspection.
        write_json(session.base / "stage2" / "checkpoint.json", {
            "schema_text": schema_text,
            "property_atoms": [to_dict(a) for a in prop_atoms],
            "approved_atoms": [to_dict(a) for a in plan.properties],
            "decisions": [to_dict(d) for d in decisions2] + (
                [to_dict(pending_decision)] if pending_decision is not None else []
            ),
            "attributions": [to_dict(a) for a in attributions2],
            "verification_logs": verification_logs,
            "completed_source_ids": sorted(completed_property_node_ids),
            "active_source_id": active_property_node.id if active_property_node else None,
            "pending_properties": (
                [[to_dict(retry_atom), False]] if retry_atom is not None else []
            ) + [[to_dict(a), batch] for a, batch in pending_property_atoms],
        })
    property_frontier_exhausted = False
    repeated_proposals: dict[str, int] = {}
    _notify_review_stage(review_atom, "Property intent review", None)
    _notify_property_progress(
        review_atom,
        event="start",
        source_total=property_frontier_total,
        source_completed=len(completed_property_node_ids),
        source_open=max(property_frontier_total - len(completed_property_node_ids), 0),
        approved=len(plan.properties),
        decisions=len(decisions2),
        proposed=len(prop_atoms),
        queued=0,
    )
    for _ in range(max_property_proposals):
        save_property_checkpoint()
        if active_property_node is None:
            active_property_node = next(
                (
                    node
                    for node in property_frontier_nodes
                    if node.id not in completed_property_node_ids
                    and node.id not in unresolved_node_ids
                ),
                None,
            )
            if active_property_node is None:
                property_frontier_exhausted = not unresolved_node_ids
                break
            node_decision_start.setdefault(active_property_node.id, len(decisions2))
            if prefetcher is not None:
                prefetcher.top_up(
                    frontier=property_frontier_nodes,
                    open_ids={
                        node.id for node in property_frontier_nodes
                        if node.id not in completed_property_node_ids and node.id not in unresolved_node_ids
                        and (node.id not in node_decision_start or node is active_property_node)
                    },
                    active=active_property_node,
                    intent_map=intent_map,
                    packet_for=lambda node: packet_for(node, 0).to_prompt_text(include_review_context=False),
                    schema_text=schema_text,
                    decisions_for=lambda node: _policy_audit_decisions(decisions2, node.id),
                    approved=plan.properties,
                    taken=approved_property_names,
                )
            pending_property_atoms = []
            _notify_property_progress(
                review_atom,
                event="source_start",
                source_id=active_property_node.id,
                source_index=property_frontier_index.get(active_property_node.id),
                source_total=property_frontier_total,
                source_completed=len(completed_property_node_ids),
                source_open=max(property_frontier_total - len(completed_property_node_ids), 0),
                approved=len(plan.properties),
                decisions=len(decisions2),
                proposed=len(prop_atoms),
                queued=0,
            )
        if not pending_property_atoms:
            active_packet = packet_for(active_property_node, len(property_context_packets) + 1)
            property_context_packets.append(active_packet)
            session.write_stage0_context_packet(active_packet.id, active_packet.to_dict())
            active_spec_text = active_packet.to_prompt_text(include_review_context=False)
            proposal_decisions = (
                decisions2
                if intent_map is None
                else _policy_audit_decisions(decisions2, active_property_node.id)
                + decisions2[node_decision_start.get(active_property_node.id, 0):]
            )
            proposal_result = (
                prefetcher.take(
                    active_property_node.id,
                    _proposal_key(active_spec_text, schema_text, proposal_decisions),
                )
                if prefetcher is not None
                else None
            )
            if proposal_result is None:
                proposal_result = propose_property_atom(
                    active_spec_text,
                    str(schema_path),
                    plan.properties,
                    proposal_decisions,
                )
            proposed = _normalize_property_proposals(proposal_result)
            objection = getattr(proposal_result, "map_objection", None) if intent_map is not None else None
            if objection:
                # The writer says the map puts this sentence in the wrong place.
                # A reviewer judges it; an approved objection changes the map,
                # and the sentence is written again for its new place.
                node_id = active_property_node.id
                audited = _policy_audit_decisions(decisions2, node_id)
                if objection.get("kind") in {"drop_sentence", "make_interpretation"} and audited:
                    # The auditor read the final policy against the document and
                    # found this sentence a requirement: the writer cannot drop it.
                    decisions2.append(AtomDecision(
                        atom_name=f"writer_map_objection:{node_id}",
                        action="reject",
                        reason="The map stands: a policy audit found this sentence is a requirement "
                        "of the policy (" + " ".join((d.reason or "")[:300] for d in audited[-2:])
                        + "). Write the condition for the map as it is, and ask for the field it needs.",
                        edit_delta={"stage": "stage2_writer_map_objection", "source_node_ids": [node_id],
                                    "objection": objection},
                    ))
                    changed = False
                elif writer_objections_left <= 0 or writer_objection_counts.get(node_id, 0) >= 2:
                    decisions2.append(AtomDecision(
                        atom_name=f"writer_map_objection:{node_id}",
                        action="reject",
                        reason="The map stands: no more map objections are considered for this "
                        "requirement. Write the condition for the map as it is.",
                        edit_delta={"stage": "stage2_writer_map_objection", "source_node_ids": [node_id],
                                    "objection": objection},
                    ))
                    changed = False
                else:
                    writer_objections_left -= 1
                    writer_objection_counts[node_id] = writer_objection_counts.get(node_id, 0) + 1
                    changed, objection_decision, left_map = _judge_writer_objection(
                        intent_map=intent_map,
                        objection=objection,
                        node=active_property_node,
                        source_doc=source_doc,
                        schema_text=schema_text,
                        review_atom=judge_map_objection or review_atom,
                        index=MAX_WRITER_OBJECTIONS - writer_objections_left,
                    )
                    decisions2.append(objection_decision)
                session.write_stage2_decisions(decisions2)
                if changed:
                    affected = {node_id, *left_map}
                    live = {atom.name for atom in intent_map.grounding(plan.properties).values()}
                    stale = [
                        atom for atom in plan.properties
                        if atom.constraint_type == "condition" and atom.name not in live
                        and set(atom_source_ids(atom)) & affected
                    ]
                    for atom in stale:
                        plan.properties.remove(atom)
                        approved_property_names.discard(atom.name)
                        decisions2.append(AtomDecision(
                            atom_name=atom.name,
                            action="reject",
                            reason="The intent map changed after the writer's objection: this condition "
                            "no longer belongs to any scope of its requirement.",
                            edit_delta={"stage": "stage2_writer_map_objection",
                                        "source_node_ids": atom_source_ids(atom)},
                        ))
                    session.write_stage2_approved_atoms(plan.properties)
                    session.write_stage2_decisions(decisions2)
                    record_path = session.base / "stage0" / "intent_map.json"
                    record = _read_json(record_path, {})
                    record["map"] = intent_map.to_dict()
                    record.setdefault("writer_objections", []).append(
                        {"node_id": node_id, "objection": objection, "left_the_map": sorted(left_map),
                         "revoked": [a.name for a in stale]},
                    )
                    write_json(record_path, record)
                    property_frontier_nodes = [
                        source_doc.by_id[n] for n in intent_map.condition_node_ids(source_doc)
                        if intent_map.scopes_for_node(n)
                    ]
                    frontier_ids = [node.id for node in property_frontier_nodes]
                    property_frontier_total = len(property_frontier_nodes)
                    property_frontier_index = {
                        node.id: index for index, node in enumerate(property_frontier_nodes, start=1)
                    }
                    completed_property_node_ids.difference_update(affected - {node_id})
                    pending_property_atoms = []
                    active_packet = None
                    active_spec_text = ""
                    if node_id not in frontier_ids:
                        completed_property_node_ids.discard(node_id)
                        active_property_node = None
                    continue
            fingerprint = hashlib.sha256(json.dumps({
                "source": active_property_node.id,
                "schema": schema_text,
                "approved": [to_dict(a) for a in plan.properties],
                "proposal": [to_dict(a) for a in proposed],
            }, sort_keys=True).encode()).hexdigest()
            repeated_proposals[fingerprint] = repeated_proposals.get(fingerprint, 0) + 1
            if repeated_proposals[fingerprint] >= 3:
                if intent_map is None:
                    raise RuntimeError(
                        f"Property authoring made no progress on source {active_property_node.id} "
                        "after three identical proposals. Reviews are saved; inspect the source "
                        "and review feedback before resuming."
                    )
                give_up_on_node(
                    active_property_node,
                    "Three identical proposals without progress; reported before synthesis.",
                )
                active_property_node = None
                active_packet = None
                active_spec_text = ""
                continue
            proposal_was_batch = isinstance(proposal_result, list)
            if intent_map is not None:
                taken = set(approved_property_names)
                for atom in proposed:
                    _ground_in_condition(atom, active_property_node, taken)
            pending_property_atoms.extend(
                (attach_source_ids(atom, active_packet.focus_node_ids), proposal_was_batch)
                for atom in proposed
            )
            save_property_checkpoint()
            if intent_map is not None:
                _prefetch_bundle_reviews(
                    review_atom,
                    [atom for atom, _ in pending_property_atoms],
                    intent_map=intent_map,
                    node=active_property_node,
                    approved=plan.properties,
                    schema_path=schema_path,
                    workdir=session.base / "stage2" / "slice_safety_batch",
                )
            _notify_property_progress(
                review_atom,
                event="bundle_proposed",
                source_id=active_property_node.id,
                source_index=property_frontier_index.get(active_property_node.id),
                source_total=property_frontier_total,
                source_completed=len(completed_property_node_ids),
                source_open=max(property_frontier_total - len(completed_property_node_ids), 0),
                packet_id=active_packet.id,
                bundle_size=len(proposed),
                approved=len(plan.properties),
                decisions=len(decisions2),
                proposed=len(prop_atoms),
                queued=len(pending_property_atoms),
            )
            if not pending_property_atoms:
                completion_blocker = (
                    _map_completion_blocker(intent_map, active_property_node, plan.properties)
                    if intent_map is not None
                    else _source_node_completion_blocker(active_packet.focus_node_ids, plan.properties)
                )
                if completion_blocker is not None:
                    decisions2.append(
                        AtomDecision(
                            atom_name=f"coverage_audit_{active_property_node.id}",
                            action="reject",
                            reason=completion_blocker,
                            edit_delta={
                                "stage": "stage2_source_node_completion",
                                "source_node_ids": list(active_packet.focus_node_ids),
                            },
                        ),
                    )
                    session.write_stage2_decisions(decisions2)
                    _notify_property_progress(
                        review_atom,
                        event="coverage_blocked",
                        source_id=active_property_node.id,
                        source_index=property_frontier_index.get(active_property_node.id),
                        source_total=property_frontier_total,
                        source_completed=len(completed_property_node_ids),
                        source_open=max(
                            property_frontier_total - len(completed_property_node_ids),
                            0,
                        ),
                        approved=len(plan.properties),
                        decisions=len(decisions2),
                        proposed=len(prop_atoms),
                        queued=0,
                        reason=completion_blocker,
                    )
                    if intent_map is not None and _attempts_exhausted(node_attempts, active_property_node):
                        give_up_on_node(active_property_node, completion_blocker)
                        active_property_node = None
                        active_packet = None
                        active_spec_text = ""
                    continue
                completed_property_node_ids.add(active_property_node.id)
                session.write_stage0_coverage_ledger(
                    build_coverage_ledger(
                        source_doc,
                        completed_property_node_ids=completed_property_node_ids,
                        schema_packets=schema_context_packets,
                        property_packets=property_context_packets,
                        frontier_ids=frontier_ids,
                    ),
                )
                _notify_property_progress(
                    review_atom,
                    event="source_complete",
                    source_id=active_property_node.id,
                    source_index=property_frontier_index.get(active_property_node.id),
                    source_total=property_frontier_total,
                    source_completed=len(completed_property_node_ids),
                    source_open=max(property_frontier_total - len(completed_property_node_ids), 0),
                    approved=len(plan.properties),
                    decisions=len(decisions2),
                    proposed=len(prop_atoms),
                    queued=0,
                )
                active_property_node = None
                continue
        atom, atom_from_batch = pending_property_atoms.pop(0)
        if active_packet is None:
            raise RuntimeError("Stage 2 property packet missing for queued atom")
        _notify_property_progress(
            review_atom,
            event="atom_review",
            source_id=active_property_node.id if active_property_node is not None else None,
            source_index=(
                property_frontier_index.get(active_property_node.id)
                if active_property_node is not None else None
            ),
            source_total=property_frontier_total,
            source_completed=len(completed_property_node_ids),
            source_open=max(property_frontier_total - len(completed_property_node_ids), 0),
            atom_name=atom.name,
            approved=len(plan.properties),
            decisions=len(decisions2),
            proposed=len(prop_atoms),
            queued=len(pending_property_atoms),
        )
        # With the map and a spent gap budget the schema is fixed: Cedar
        # validation of the atom is the real check, and a declared hook the
        # schema lacks fails there and is repaired within the schema.
        schema_fixed_here = intent_map is not None and (
            _schema_gap_budget_spent(schema_gap_repair_limit, schema_gap_repair_count)
            or (active_property_node is not None and active_property_node.id in schema_refusals)
        )
        support_gaps = (
            []
            if schema_fixed_here
            else missing_schema_support(atom.required_schema_support, schema_text)
        )
        if support_gaps:
            gap_reason = (
                "The proposed property atom depends on schema support that is "
                "not present yet:\n"
                f"{describe_missing_schema_support(support_gaps)}"
            )
            schema_gap = {
                "atom_name": atom.name,
                "stage": "stage2_pre_review_schema_support",
                "reason": gap_reason,
                "tags": ["property_required_schema_support"],
                "required_action": "repair_schema_before_property_review",
                "repair_plan": {
                    "action": "repair_schema",
                    "reason": gap_reason,
                    "repair_instruction": gap_reason,
                },
                "missing_support": [to_dict(item.support) | {"detail": item.detail} for item in support_gaps],
            }
            schema_gaps.append(schema_gap)
            session.write_stage1_5_schema_gaps(schema_gaps)
            if (
                schema_gap_repair_limit is not None
                and schema_gap_repair_count >= schema_gap_repair_limit
            ):
                _write_stage0_artifacts(
                    session,
                    source_doc,
                    schema_context_packets,
                    property_context_packets,
                    completed_property_node_ids,
                    schema_atoms=approved_schema_atoms,
                    property_atoms=plan.properties,
                    schema_gaps=schema_gaps,
                )
                session.flush_transcript()
                return AuthorResult(
                    session_id=session_id,
                    session_dir=session.base,
                    candidate_path=Path(""),
                    plan=plan,
                    schema_text=schema_text,
                    final_user_approved=False,
                    notes=[
                        "Stage 2 found more schema gaps than the repair budget "
                        f"({schema_gap_repair_limit}); stopped before property review.",
                    ],
                )
            support_key = (atom.name, *sorted(item.detail for item in support_gaps))
            if (
                support_key in repaired_support
                and intent_map is not None
                and active_property_node is not None
            ):
                schema_refusals[active_property_node.id] = (
                    "A schema repair for this support was applied, but the support is "
                    "still missing: " + describe_missing_schema_support(support_gaps)
                )
                pending_property_atoms.insert(0, (atom, atom_from_batch))
                continue
            repaired = _repair_schema_gap_and_validate(
                spec_text=active_spec_text,
                schema_text=schema_text,
                schema_path=schema_path,
                gap=schema_gap,
                session=session,
                review_atom=review_atom,
                propose_schema_atoms=propose_schema_atoms,
                fix_schema=fix_schema,
                draft=draft,
                approved_schema_atoms=approved_schema_atoms,
                approved_schema_names=approved_schema_names,
                repair_records=schema_gap_repairs,
            )
            if repaired is None and intent_map is not None and active_property_node is not None:
                schema_refusals[active_property_node.id] = _schema_refusal_reason(schema_gap_repairs)
                pending_property_atoms.insert(0, (atom, atom_from_batch))
                continue
            if repaired is None:
                _write_stage0_artifacts(
                    session,
                    source_doc,
                    schema_context_packets,
                    property_context_packets,
                    completed_property_node_ids,
                    schema_atoms=approved_schema_atoms,
                    property_atoms=plan.properties,
                    schema_gaps=schema_gaps,
                )
                session.flush_transcript()
                return AuthorResult(
                    session_id=session_id,
                    session_dir=session.base,
                    candidate_path=Path(""),
                    plan=plan,
                    schema_text=schema_text,
                    final_user_approved=False,
                    notes=[
                        "Stage 2 found schema support required by a proposed "
                        f"property atom but could not produce an approved schema repair for "
                        f"`{atom.name}`: {gap_reason}",
                    ],
                )
            schema_text = repaired
            schema_gap_repair_count += 1
            repaired_support.add(support_key)
            _notify_schema_ready(review_atom, schema_text)
            if atom_from_batch:
                pending_property_atoms.insert(0, (atom, atom_from_batch))
            continue
        prop_atoms.append(atom)
        attributions2.append(
            AttributionDecision(atom_name=atom.name, span_text=atom.source_excerpt),
        )
        session.write_stage2_proposed_atoms(prop_atoms)
        session.write_stage2_attribution_decisions(attributions2)
        if atom.name in approved_property_names:
            decisions2.append(_duplicate_decision(atom.name, "property"))
            session.write_stage2_decisions(decisions2)
            continue
        current_atom = atom
        rejection_history: list[dict[str, str]] = []
        repairs_attempted = 0
        prior_repairs_attempted: set[str] = set()
        unrepaired_prior_conflict: str | None = None
        pending_schema_gap: dict[str, Any] | None = None
        while True:
            symbolic_verify_atom(current_atom, str(schema_path), prior_atoms=plan.properties)
            if intent_map is not None and active_property_node is not None:
                _check_against_map(intent_map, current_atom, active_property_node)
                _check_safety_in_slice(
                    intent_map, current_atom, active_property_node, plan.properties, schema_path,
                    session.base / "stage2" / "slice_safety",
                )
            field_error = _undeclared_field_error(current_atom, schema_text) if noisy else ""
            field_note = ""
            if (
                field_error
                and intent_map is not None
                and propose_schema_atoms is not None
                and active_property_node is not None
                and active_property_node.id not in late_completion_tried
            ):
                # The schema completion missed a field this requirement needs:
                # ask once more for this requirement, then check the same atom.
                late_completion_tried.add(active_property_node.id)
                completed_schema = _complete_schema_for_map(
                    intent_map=intent_map,
                    source_doc=source_doc,
                    spec_text=spec_text,
                    schema_text=schema_text,
                    schema_path=schema_path,
                    session=session,
                    review_atom=review_atom,
                    propose_schema_atoms=propose_schema_atoms,
                    nodes=[active_property_node.id],
                    note=" ".join([field_error, *(
                        "A policy audit found the declared fields cannot express this requirement: " + (d.reason or "")
                        for d in _policy_audit_decisions(decisions2, active_property_node.id)
                    )]),
                )
                if completed_schema != schema_text:
                    schema_text = completed_schema
                    _notify_schema_ready(review_atom, schema_text)
                    continue
            if field_error and active_property_node is not None and active_property_node.id in late_completion_tried:
                field_note = NO_NEW_FIELD_NOTE
            verification_logs[current_atom.name] = list(current_atom.symbolic_verification_log)
            reviewed_atom, decision = _normalize_review_result(
                current_atom,
                review_atom(current_atom),
            )
            if field_note and decision.action == "reject":
                decision = replace(decision, reason=field_note + " " + (decision.reason or ""))
            if decision.action == "reject" and repairs_attempted < 2:
                # Persist the user's feedback before calling a potentially slow
                # repair planner. Recovery may repropose, but must not forget it.
                session.write_stage2_decisions([*decisions2, decision])
                save_property_checkpoint(retry_atom=current_atom, pending_decision=decision)
                reason = decision.reason or "Rejected during HITL property review"
                schema_cannot_change = intent_map is not None and (
                    _schema_gap_budget_spent(schema_gap_repair_limit, schema_gap_repair_count)
                    or (active_property_node is not None and active_property_node.id in schema_refusals)
                )
                if (
                    schema_cannot_change
                    and not reason.startswith("Model review")
                    and _only_single_atom_failures(list(current_atom.symbolic_verification_log))
                ):
                    # A Cedar check of this atom alone failed and the schema
                    # cannot change: rewriting the atom is the only repair.
                    refusal = schema_refusals.get(active_property_node.id, "") if active_property_node else ""
                    fixed = (
                        f"The schema review refused to add what this atom needs: {refusal} "
                        "The schema will not change for this requirement."
                        if refusal
                        else "The schema is fixed: it cannot gain entities, attributes, or "
                        "context fields."
                    )
                    repair_plan = PropertyRepairPlan(
                        action="repair_current_property",
                        reason="A Cedar check of this atom failed.",
                        repair_instruction=(
                            f"{fixed} Rewrite the atom using only what the schema already declares. {reason}"
                            if "type-correct: FAILED" in reason else reason
                        ),
                    )
                else:
                    repair_plan = plan_property_repair(
                        active_spec_text,
                        str(schema_path),
                        current_atom,
                        decision,
                        plan.properties,
                        schema_text,
                        list(current_atom.symbolic_verification_log),
                    )
                refusal = (
                    schema_refusals.get(active_property_node.id, "")
                    if active_property_node is not None
                    else ""
                )
                if (
                    repair_plan.action == "repair_schema"
                    and intent_map is not None
                    and (
                        refusal
                        or _schema_gap_budget_spent(schema_gap_repair_limit, schema_gap_repair_count)
                    )
                ):
                    # The schema cannot change any more, or not for this
                    # requirement, so the atom has to be rewritten within it. A
                    # requirement it cannot express stays unsolved and stops the
                    # run by name.
                    fixed = (
                        f"The schema review refused to add what this atom needs: {refusal} "
                        "The schema will not change for this requirement."
                        if refusal
                        else "The schema is fixed: it cannot gain entities, attributes, or "
                        "context fields."
                    )
                    repair_plan = replace(
                        repair_plan,
                        action="repair_current_property",
                        repair_instruction=(
                            f"{fixed} Rewrite the atom using only what the schema "
                            "already declares. " + (repair_plan.repair_instruction or reason)
                        ),
                    )
                repair_plans.append(
                    {
                        "atom_name": current_atom.name,
                        "reviewer_reason": reason,
                        "action": repair_plan.action,
                        "target_atom": repair_plan.target_atom,
                        "reason": repair_plan.reason,
                        "repair_instruction": repair_plan.repair_instruction,
                        "schema_gap_summary": repair_plan.schema_gap_summary,
                        "symbolic_log": list(current_atom.symbolic_verification_log),
                    },
                )
                session.write_stage2_repair_plans(repair_plans)
                if repair_plan.action == "repair_prior_property":
                    if repair_property_atom is None:
                        unrepaired_prior_conflict = (
                            "Property repair planner selected prior-property repair, "
                            "but no property repair callback is configured."
                        )
                        rejection_history.append(
                            {
                                "atom_name": reviewed_atom.name,
                                "reason": reason,
                                "action": "prior_property_repair_unavailable",
                            },
                        )
                        decision.edit_delta.setdefault("reject_history", rejection_history)
                        break
                    prior_repaired = _repair_named_prior_property(
                        spec_text=active_spec_text,
                        schema_path=schema_path,
                        current_atom=current_atom,
                        repair_plan=repair_plan,
                        plan=plan,
                        approved_property_names=approved_property_names,
                        prior_repairs_attempted=prior_repairs_attempted,
                        repair_property_atom=repair_property_atom,
                        review_atom=review_atom,
                        decisions=decisions2,
                        session=session,
                        verification_logs=verification_logs,
                    )
                    if prior_repaired:
                        save_property_checkpoint(retry_atom=current_atom, pending_decision=decision)
                        rejection_history.append(
                            {
                                "atom_name": reviewed_atom.name,
                                "reason": reason,
                                "action": "repaired_conflicting_prior_property",
                            },
                        )
                        continue
                    unrepaired_prior_conflict = repair_plan.reason
                    rejection_history.append(
                        {
                            "atom_name": reviewed_atom.name,
                            "reason": reason,
                            "action": "prior_property_repair_failed",
                        },
                    )
                    decision.edit_delta.setdefault("reject_history", rejection_history)
                    break
                if repair_plan.action == "repair_schema":
                    pending_schema_gap = {
                        "atom_name": decision.atom_name,
                        "stage": "stage2_property_review",
                        "reason": repair_plan.schema_gap_summary
                        or repair_plan.repair_instruction
                        or repair_plan.reason,
                        "tags": [],
                        "required_action": "repair_schema_before_synthesis",
                        "repair_plan": {
                            "action": repair_plan.action,
                            "reason": repair_plan.reason,
                            "repair_instruction": repair_plan.repair_instruction,
                        },
                    }
                    rejection_history.append(
                        {
                            "atom_name": reviewed_atom.name,
                            "reason": reason,
                            "action": "repair_schema",
                        },
                    )
                    decision.edit_delta.setdefault("reject_history", rejection_history)
                    break
                if repair_plan.action in {"reject_current", "ask_user_clarification"}:
                    rejection_history.append(
                        {
                            "atom_name": reviewed_atom.name,
                            "reason": repair_plan.reason,
                            "action": repair_plan.action,
                        },
                    )
                    decision.edit_delta.setdefault("reject_history", rejection_history)
                    break
                if repair_plan.action != "repair_current_property":
                    unrepaired_prior_conflict = (
                        "Unknown property repair action from planner: "
                        f"{repair_plan.action}"
                    )
                    decision.edit_delta.setdefault("reject_history", rejection_history)
                    break
                if repair_property_atom is None:
                    rejection_history.append(
                        {
                            "atom_name": reviewed_atom.name,
                            "reason": reason,
                            "action": "current_property_repair_unavailable",
                        },
                    )
                    decision.edit_delta.setdefault("reject_history", rejection_history)
                    break
                replacement = repair_property_atom(
                    active_spec_text,
                    str(schema_path),
                    reviewed_atom,
                    repair_plan.repair_instruction or reason,
                    plan.properties,
                )
                if replacement is not None:
                    if intent_map is not None and active_property_node is not None:
                        _ground_in_condition(replacement, active_property_node, set(approved_property_names))
                    replacement = attach_source_ids(replacement, active_packet.focus_node_ids)
                    replacement = _align_repaired_property_atom(
                        rejected_atom=reviewed_atom,
                        replacement=replacement,
                        reason=reason,
                    )
                rejection_history.append(
                    {
                        "atom_name": reviewed_atom.name,
                        "reason": reason,
                    },
                )
                repairs_attempted += 1
                if replacement is not None:
                    current_atom = replacement
                    continue
            if (
                decision.action == "approve"
                and isinstance(reviewed_atom, PropertyAtom)
                and reviewed_atom is not current_atom
            ):
                symbolic_verify_atom(reviewed_atom, str(schema_path), prior_atoms=plan.properties)
                if intent_map is not None and active_property_node is not None:
                    _check_against_map(intent_map, reviewed_atom, active_property_node)
                    _check_safety_in_slice(
                        intent_map, reviewed_atom, active_property_node, plan.properties, schema_path,
                        session.base / "stage2" / "slice_safety",
                    )
                verification_logs[reviewed_atom.name] = list(
                    reviewed_atom.symbolic_verification_log,
                )
            if rejection_history:
                decision.edit_delta.setdefault("reject_history", rejection_history)
                if decision.action == "approve":
                    decision.edit_delta["replaced_after_reject"] = True
            break
        # Mirror the symbolic_verified flag onto the decision log so the
        # corpus captures both fields per §1.4.
        decision.symbolic_verified = getattr(reviewed_atom, "symbolic_verified", False)
        if decision.action == "approve":
            if reviewed_atom.name in approved_property_names:
                decisions2.append(_duplicate_decision(reviewed_atom.name, "property"))
                continue
            reviewed_atom.intent_acknowledged_by_user = (
                decision.intent_acknowledged_by_user
            )
            plan.properties.append(reviewed_atom)
            approved_property_names.add(reviewed_atom.name)
            session.write_stage2_approved_atoms(plan.properties)
        decisions2.append(decision)
        session.write_stage2_decisions(decisions2)
        session.write_stage2_symbolic_verification_logs(verification_logs)
        save_property_checkpoint()
        if decision.action == "approve":
            if run_incremental_checks:
                _run_incremental_candidate_check(
                    session=session,
                    records=incremental_candidates,
                    synthesize=synthesize,
                    spec_path=spec_path,
                    schema_text=schema_text,
                    plan=plan,
                    approved_schema_atoms=approved_schema_atoms,
                    score_candidate=score_candidate,
                )
        _notify_property_progress(
            review_atom,
            event="atom_decision",
            source_id=active_property_node.id if active_property_node is not None else None,
            source_index=(
                property_frontier_index.get(active_property_node.id)
                if active_property_node is not None else None
            ),
            source_total=property_frontier_total,
            source_completed=len(completed_property_node_ids),
            source_open=max(property_frontier_total - len(completed_property_node_ids), 0),
            atom_name=getattr(reviewed_atom, "name", decision.atom_name),
            decision=decision.action,
            approved=len(plan.properties),
            rejected=sum(1 for item in decisions2 if item.action != "approve"),
            decisions=len(decisions2),
            proposed=len(prop_atoms),
            queued=len(pending_property_atoms),
        )
        if unrepaired_prior_conflict is not None and not noisy:
            session.write_stage2_intent_graph(
                build_property_intent_graph(plan.properties),
            )
            session.write_stage2_symbolic_verification_logs(verification_logs)
            session.write_stage2_adversarial_examples(
                {
                    a.name: [_example_to_dict(e) for e in a.examples_adversarial]
                    for a in plan.properties
                },
            )
            _notify_review_stage_complete(review_atom, "Property intent review", decisions2)
            _notify_property_plan_ready(review_atom, plan.properties)
            _write_stage0_artifacts(
                session,
                source_doc,
                schema_context_packets,
                property_context_packets,
                completed_property_node_ids,
                schema_atoms=approved_schema_atoms,
                property_atoms=plan.properties,
                schema_gaps=schema_gaps,
            )
            session.flush_transcript()
            return AuthorResult(
                session_id=session_id,
                session_dir=session.base,
                candidate_path=Path(""),
                plan=plan,
                schema_text=schema_text,
                final_user_approved=False,
                notes=[
                    "Stage 2 stopped before synthesis because HITL requested "
                    "repair of a conflicting prior property, but no approved "
                    f"prior-property repair was produced: {unrepaired_prior_conflict}",
                ],
            )
        schema_gap = pending_schema_gap
        if schema_gap is not None:
            schema_gaps.append(schema_gap)
            session.write_stage1_5_schema_gaps(schema_gaps)
            if (
                schema_gap_repair_limit is not None
                and schema_gap_repair_count >= schema_gap_repair_limit
            ):
                session.write_stage2_intent_graph(
                    build_property_intent_graph(plan.properties),
                )
                session.write_stage2_symbolic_verification_logs(verification_logs)
                session.write_stage2_adversarial_examples(
                    {
                        a.name: [_example_to_dict(e) for e in a.examples_adversarial]
                        for a in plan.properties
                    },
                )
                _notify_review_stage_complete(review_atom, "Property intent review", decisions2)
                _notify_property_plan_ready(review_atom, plan.properties)
                _write_stage0_artifacts(
                    session,
                    source_doc,
                    schema_context_packets,
                    property_context_packets,
                    completed_property_node_ids,
                    schema_atoms=approved_schema_atoms,
                    property_atoms=plan.properties,
                    schema_gaps=schema_gaps,
                )
                session.flush_transcript()
                return AuthorResult(
                    session_id=session_id,
                    session_dir=session.base,
                    candidate_path=Path(""),
                    plan=plan,
                    schema_text=schema_text,
                    final_user_approved=False,
                    notes=[
                        "Stage 2 found more schema gaps than the repair budget "
                        f"({schema_gap_repair_limit}); stopped before synthesis.",
                    ],
            )
            repaired = _repair_schema_gap_and_validate(
                spec_text=active_spec_text,
                schema_text=schema_text,
                schema_path=schema_path,
                gap=schema_gap,
                session=session,
                review_atom=review_atom,
                propose_schema_atoms=propose_schema_atoms,
                fix_schema=fix_schema,
                draft=draft,
                approved_schema_atoms=approved_schema_atoms,
                approved_schema_names=approved_schema_names,
                repair_records=schema_gap_repairs,
            )
            if repaired is None and intent_map is not None and active_property_node is not None:
                schema_refusals[active_property_node.id] = _schema_refusal_reason(schema_gap_repairs)
                continue
            if repaired is None:
                session.write_stage2_intent_graph(
                    build_property_intent_graph(plan.properties),
                )
                session.write_stage2_symbolic_verification_logs(verification_logs)
                session.write_stage2_adversarial_examples(
                    {
                        a.name: [_example_to_dict(e) for e in a.examples_adversarial]
                        for a in plan.properties
                    },
                )
                _notify_review_stage_complete(review_atom, "Property intent review", decisions2)
                _notify_property_plan_ready(review_atom, plan.properties)
                _write_stage0_artifacts(
                    session,
                    source_doc,
                    schema_context_packets,
                    property_context_packets,
                    completed_property_node_ids,
                    schema_atoms=approved_schema_atoms,
                    property_atoms=plan.properties,
                    schema_gaps=schema_gaps,
                )
                session.flush_transcript()
                return AuthorResult(
                    session_id=session_id,
                    session_dir=session.base,
                    candidate_path=Path(""),
                    plan=plan,
                    schema_text=schema_text,
                    final_user_approved=False,
                    notes=[
                        "Stage 2 found a schema gap but could not produce an approved "
                        f"schema repair for `{schema_gap['atom_name']}`: "
                        f"{schema_gap['reason']}",
                    ],
                )
            schema_text = repaired
            schema_gap_repair_count += 1
            _notify_schema_ready(review_atom, schema_text)
            continue
        if (
            atom_from_batch
            and not pending_property_atoms
            and active_property_node is not None
            and active_packet is not None
        ):
            completion_blocker = (
                _map_completion_blocker(intent_map, active_property_node, plan.properties)
                if intent_map is not None
                else _source_node_completion_blocker(active_packet.focus_node_ids, plan.properties)
            )
            if completion_blocker is not None:
                decisions2.append(
                    AtomDecision(
                        atom_name=f"coverage_audit_{active_property_node.id}",
                        action="reject",
                        reason=completion_blocker,
                        edit_delta={
                            "stage": "stage2_source_node_completion",
                            "source_node_ids": list(active_packet.focus_node_ids),
                        },
                    ),
                )
                session.write_stage2_decisions(decisions2)
                _notify_property_progress(
                    review_atom,
                    event="coverage_blocked",
                    source_id=active_property_node.id,
                    source_index=property_frontier_index.get(active_property_node.id),
                    source_total=property_frontier_total,
                    source_completed=len(completed_property_node_ids),
                    source_open=max(
                        property_frontier_total - len(completed_property_node_ids),
                        0,
                    ),
                    approved=len(plan.properties),
                    decisions=len(decisions2),
                    proposed=len(prop_atoms),
                    queued=0,
                    reason=completion_blocker,
                )
                if intent_map is not None and _attempts_exhausted(node_attempts, active_property_node):
                    give_up_on_node(active_property_node, completion_blocker)
                    active_property_node = None
                    active_packet = None
                    active_spec_text = ""
                continue
            completed_property_node_ids.add(active_property_node.id)
            session.write_stage0_coverage_ledger(
                build_coverage_ledger(
                    source_doc,
                    completed_property_node_ids=completed_property_node_ids,
                    schema_packets=schema_context_packets,
                    property_packets=property_context_packets,
                    frontier_ids=frontier_ids,
                ),
            )
            _notify_property_progress(
                review_atom,
                event="source_complete",
                source_id=active_property_node.id,
                source_index=property_frontier_index.get(active_property_node.id),
                source_total=property_frontier_total,
                source_completed=len(completed_property_node_ids),
                source_open=max(property_frontier_total - len(completed_property_node_ids), 0),
                approved=len(plan.properties),
                decisions=len(decisions2),
                proposed=len(prop_atoms),
                queued=0,
            )
            active_property_node = None
            active_packet = None
            active_spec_text = ""
    property_frontier_exhausted = all(node.id in completed_property_node_ids for node in property_frontier_nodes)
    save_property_checkpoint()
    if prefetcher is not None:
        prefetcher.close()
        write_json(session.base / "stage2" / "prefetch.json", prefetcher.stats)
    dropped_requirements: list[dict[str, Any]] = []
    # A source can be complete while its map is not solved (a policy audit can
    # put a completed sentence into a new slice or scope): drop the unsolved
    # part then too, in the direction that allows less, instead of stopping.
    if noisy and intent_map is not None and (
        not property_frontier_exhausted or not intent_map.status(plan.properties)["root_solved"]
    ):
        node_text = {node.id: node.text for node in source_doc.nodes}
        give_up_reasons = {
            d.edit_delta.get("source_node_ids", [""])[0]: d.reason
            for d in decisions2 if d.atom_name.startswith("unresolved_")
        }
        dropped_requirements = intent_map.drop_unsolved(
            plan.properties, _no_condition_nodes(prop_atoms, decisions2, plan.properties),
        )
        for item in dropped_requirements:
            item["text"] = node_text.get(item["node_id"], "")
            item["reason"] = give_up_reasons.get(
                item["node_id"], "Not reached within the proposal budget."
            )
        property_frontier_exhausted = True
    if noisy and intent_map is not None and property_frontier_exhausted:
        slice_answers: list[dict[str, Any]] = []
        dropped_requirements += intent_map.drop_unconditional_slices(
            plan.properties,
            lambda atom: _states_no_condition(atom.reference_cedar),
            keep=lambda scope, sl, others: _keep_unconditional_slice(
                intent_map, source_doc, scope, sl, others, review_atom, slice_answers,
            ),
        )
        write_json(session.base / "stage2" / "unconditional_slices.json", slice_answers)
        if dropped_requirements:
            write_json(session.base / "stage2" / "dropped_requirements.json", dropped_requirements)
            write_json(session.base / "stage0" / "intent_map_after_drops.json", intent_map.to_dict())
    if not property_frontier_exhausted:
        decisions2.append(
            AtomDecision(
                atom_name="stage2_property_elicitation_limit",
                action="reject",
                reason=(
                    "Stopped after "
                    f"{max_property_proposals} property proposals without an explicit completion signal."
                ),
            ),
        )

    # ──── Stage 1.5: schema amendments forced by approved sugar atoms ────
    amendments = _detect_schema_amendments(plan.properties)
    session.write_stage1_5_amendments(amendments)
    # Current behavior records host-application obligations; it does not
    # rewrite the schema automatically.

    if not prop_atoms:
        session.write_stage2_proposed_atoms(prop_atoms)
        session.write_stage2_attribution_decisions(attributions2)
    session.write_stage2_decisions(decisions2)
    session.write_stage2_approved_atoms(plan.properties)
    _notify_property_progress(
        review_atom,
        event="complete" if property_frontier_exhausted else "stopped",
        source_total=property_frontier_total,
        source_completed=len(completed_property_node_ids),
        source_open=max(property_frontier_total - len(completed_property_node_ids), 0),
        approved=len(plan.properties),
        rejected=sum(1 for item in decisions2 if item.action != "approve"),
        decisions=len(decisions2),
        proposed=len(prop_atoms),
        queued=0,
    )
    _notify_review_stage_complete(review_atom, "Property intent review", decisions2)
    _notify_property_plan_ready(review_atom, plan.properties)
    session.write_stage2_intent_graph(
        build_property_intent_graph(plan.properties),
    )
    session.write_stage2_symbolic_verification_logs(verification_logs)
    session.write_stage2_adversarial_examples(
        {a.name: [_example_to_dict(e) for e in a.examples_adversarial] for a in plan.properties},
    )
    if not property_frontier_exhausted:
        _write_stage0_artifacts(
            session,
            source_doc,
            schema_context_packets,
            property_context_packets,
            completed_property_node_ids,
            schema_atoms=approved_schema_atoms,
            property_atoms=plan.properties,
            schema_gaps=schema_gaps,
        )
        session.flush_transcript()
        open_nodes = [
            node.id
            for node in property_frontier_nodes
            if node.id not in completed_property_node_ids
        ]
        if intent_map is not None:
            write_json(session.base / "stage2" / "map_status.json", intent_map.status(plan.properties))
        return AuthorResult(
            session_id=session_id,
            session_dir=session.base,
            candidate_path=Path(""),
            plan=plan,
            schema_text=schema_text,
            final_user_approved=False,
            notes=(
                _map_stop_notes(intent_map, source_doc, plan.properties)
                if intent_map is not None
                else [
                    "Stage 2 stopped before covering the full source DAG; "
                    f"{len(open_nodes)} authorization source node(s) remain open.",
                ]
            ),
        )

    # ──── Stage 2 boundaries: calculated from the intent map ────
    boundary_plan = plan
    if intent_map is not None:
        status = intent_map.status(plan.properties)
        write_json(session.base / "stage2" / "map_status.json", status)
        derived, derive_issues = derive_boundary_atoms(intent_map, plan.properties, cedar_path=CEDAR_PATH)
        slice_problems = _dead_slice_floors(
            derived, schema_path, session.base / "stage2" / "derived",
            intent_map=intent_map, approved=plan.properties,
        )
        derive_issues += [p["detail"] for p in slice_problems]
        write_json(session.base / "stage2" / "derived_boundaries.json", {
            "atoms": [to_dict(a) for a in derived],
            "issues": derive_issues,
            # Each problem names the conditions that cause it, so the run's
            # feedback loop can send them back to the writer.
            "slice_problems": slice_problems,
        })
        if not status["root_solved"] or derive_issues:
            _write_stage0_artifacts(
                session,
                source_doc,
                schema_context_packets,
                property_context_packets,
                completed_property_node_ids,
                schema_atoms=approved_schema_atoms,
                property_atoms=plan.properties,
                schema_gaps=schema_gaps,
            )
            session.flush_transcript()
            return AuthorResult(
                session_id=session_id,
                session_dir=session.base,
                candidate_path=Path(""),
                plan=plan,
                schema_text=schema_text,
                final_user_approved=False,
                notes=(
                    _map_stop_notes(intent_map, source_doc, plan.properties)
                    if not status["root_solved"]
                    else ["Stopped before synthesis: " + "; ".join(derive_issues[:6])]
                ),
            )
        boundary_plan = VerificationPlanDraft(properties=derived)

    # ──── Stage 1.75: pre-synthesis unsat detection ────
    consistency_plan = compile_plan_for_consistency(boundary_plan)
    consistency = symbolic_consistency_check(consistency_plan, str(schema_path))
    session.write_stage1_75_unsat_core(
        unsat=consistency.unsat,
        core=consistency.core,
        detail=consistency.detail,
    )
    if consistency.tool_error:
        _write_stage0_artifacts(
            session,
            source_doc,
            schema_context_packets,
            property_context_packets,
            completed_property_node_ids,
            schema_atoms=approved_schema_atoms,
            property_atoms=plan.properties,
            schema_gaps=schema_gaps,
        )
        session.flush_transcript()
        return AuthorResult(
            session_id=session_id,
            session_dir=session.base,
            candidate_path=Path(""),
            plan=plan,
            schema_text=schema_text,
            final_user_approved=False,
            notes=[f"Stage 1.75 verifier setup failed: {consistency.detail}"],
        )
    if consistency.unsat:
        _write_stage0_artifacts(
            session,
            source_doc,
            schema_context_packets,
            property_context_packets,
            completed_property_node_ids,
            schema_atoms=approved_schema_atoms,
            property_atoms=plan.properties,
            schema_gaps=schema_gaps,
        )
        session.flush_transcript()
        return AuthorResult(
            session_id=session_id,
            session_dir=session.base,
            candidate_path=Path(""),
            plan=plan,
            schema_text=schema_text,
            final_user_approved=False,
            notes=[f"Stage 1.75 unsat: {consistency.detail}"],
        )

    # ──── Stage 2 final compile (sugar resolution + §8.8 patches) ────
    compiled = compile_plan(boundary_plan)
    session.write_stage2_final_plan(compiled.verification_plan_py, compiled.references)

    # Materialize a complete scenario directory for Stage 3.
    stage3_spec_text = approved_target_spec(
        original_spec_name=spec_path.name,
        schema_atoms=approved_schema_atoms,
        property_atoms=[*plan.properties, *(boundary_plan.properties if intent_map else [])],
    )
    scenario_dir = _materialize_scenario_dir(
        session_dir=session.base,
        spec_text=stage3_spec_text,
        schema_text=schema_text,
        plan_py=compiled.verification_plan_py,
        references=compiled.references,
    )

    # ──── Stage 3: synthesis ────
    candidate_path = synthesize(scenario_dir)
    candidate_text = candidate_path.read_text()
    iter_log = IterationLog(
        iter_number=1,
        candidate_cedar=candidate_text,
        verifier_feedback={"passed": True, "note": "candidate produced by Stage 3 synthesizer"},
        critic_score=_critic_score_to_dict(score_candidate(candidate_text)),
    )
    session.write_stage3_iteration(iter_log)
    session.write_stage3_final_candidate(candidate_text)

    # ──── Stage 2.5: atom-to-policy traceback ────
    traceback = generate_atom_traceback(plan, str(candidate_path))
    session.write_stage2_5_traceback(traceback)
    final_user_approved = _final_user_approval_state(
        approved_schema_atoms=approved_schema_atoms,
        approved_properties=plan.properties,
        stage1_decisions=stage1_decisions_for_approval,
        stage2_decisions=decisions2,
        schema_gap_repairs=schema_gap_repairs,
    )
    if map_decision is not None and not map_decision.intent_acknowledged_by_user:
        final_user_approved = False
    final_approval_reason = (
        "All accepted schema and property atoms were explicitly acknowledged "
        "by a user."
        if final_user_approved
        else (
            "Synthesis completed, but automated or plumbing-only approvals do "
            "not constitute human semantic intent approval."
        )
    )
    session.write_stage2_5_final_decision(
        approved=final_user_approved,
        reason=final_approval_reason,
    )

    _write_stage0_artifacts(
        session,
        source_doc,
        schema_context_packets,
        property_context_packets,
        completed_property_node_ids,
        schema_atoms=approved_schema_atoms,
        property_atoms=plan.properties,
        schema_gaps=schema_gaps,
    )
    session.flush_transcript()

    return AuthorResult(
        session_id=session_id,
        session_dir=session.base,
        candidate_path=candidate_path,
        plan=plan,
        schema_text=schema_text,
        final_user_approved=final_user_approved,
        notes=[
            f"Noisy mode dropped {len({d['node_id'] for d in dropped_requirements if 'node_id' in d})} "
            f"requirement(s) and {sum(1 for d in dropped_requirements if 'slice' in d)} unconditional "
            "slice(s); see stage2/dropped_requirements.json."
        ] if dropped_requirements else [],
    )


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------

def _latest_intent_acknowledgement(
    decisions: list[AtomDecision],
    atom_name: str,
) -> bool:
    """Return whether the latest decision for ``atom_name`` is human approval."""

    for decision in reversed(decisions):
        if decision.atom_name == atom_name:
            # A duplicate proposal is skipped to preserve the already accepted
            # artifact.  That internal bookkeeping record is not a semantic
            # rejection of the accepted atom and must not erase its approval.
            if decision.edit_delta.get("duplicate_skipped"):
                continue
            return (
                decision.action == "approve"
                and decision.intent_acknowledged_by_user
            )
    return False


def _final_user_approval_state(
    *,
    approved_schema_atoms: list[Stage1AtomT],
    approved_properties: list[PropertyAtom],
    stage1_decisions: list[AtomDecision],
    stage2_decisions: list[AtomDecision],
    schema_gap_repairs: list[dict[str, Any]],
) -> bool:
    """Derive final semantic approval only from explicit human decisions.

    Automated reviewers may return ``action="approve"`` so batch runs can
    exercise composition and synthesis.  That action is not evidence of human
    intent review.  Every atom in the final accepted target must therefore
    have a latest approving decision with ``intent_acknowledged_by_user=True``.
    An empty target has no semantic approval evidence and returns false.
    """

    schema_decisions = list(stage1_decisions)
    for repair in schema_gap_repairs:
        raw_decisions = repair.get("decisions", []) if isinstance(repair, dict) else []
        for raw in raw_decisions:
            if isinstance(raw, AtomDecision):
                schema_decisions.append(raw)
            elif isinstance(raw, dict):
                schema_decisions.append(AtomDecision(**raw))

    schema_names = [atom.name for atom in approved_schema_atoms]
    property_names = [atom.name for atom in approved_properties]
    if not schema_names and not property_names:
        return False

    return all(
        _latest_intent_acknowledgement(schema_decisions, name)
        for name in schema_names
    ) and all(
        _latest_intent_acknowledgement(stage2_decisions, name)
        for name in property_names
    )


def _load_resume_checkpoint(base: Path) -> _ResumeCheckpoint:
    """Restore reviewed state verbatim; resume is not semantic target repair."""
    schema_path = base / "stage1" / "final_schema.cedarschema"
    if not schema_path.exists():
        raise FileNotFoundError(f"resume session has no final schema: {schema_path}")
    state = _read_json(base / "stage2" / "checkpoint.json", {})

    def saved(key: str, relative: str, default: Any) -> Any:
        # Do not read legacy projections when an atomic checkpoint owns the
        # value: an older interrupted write may have left a corrupt projection.
        return state[key] if key in state else _read_json(base / relative, default)

    schema_state = _read_json(base / "stage1" / "checkpoint.json", {})
    schema_atoms = [_load_stage1_atom(x) for x in _read_json(base / "stage1" / "proposed_atoms.json", [])]
    stage1_decisions = [AtomDecision(**x) for x in _read_json(base / "stage1" / "decisions.json", [])]
    if schema_state:
        approved_schema = [_load_stage1_atom(x) for x in schema_state["approved_atoms"]]
    else:
        approved_schema = _approved_stage1_atoms(schema_atoms, stage1_decisions)
    approved_schema.extend(_approved_schema_repair_atoms(base / "stage1_5" / "schema_gap_repairs.json"))
    proposed = [from_dict(PropertyAtom, x) for x in saved("property_atoms", "stage2/proposed_atoms.json", [])]
    decisions = [AtomDecision(**x) for x in saved("decisions", "stage2/decisions.json", [])]
    logs = saved("verification_logs", "stage2/symbolic_verification_logs.json", {})
    snapshot = saved("approved_atoms", "stage2/approved_atoms.json", None)
    if snapshot is None:
        approved, decisions, reopened = _approved_property_atoms_for_resume(proposed, decisions, logs)
    else:
        approved = [from_dict(PropertyAtom, x) for x in snapshot]
        reopened = set()
        for atom in approved:
            atom.intent_acknowledged_by_user = _latest_intent_acknowledgement(decisions, atom.name)
    coverage = _read_json(base / "stage0" / "coverage_ledger.json", {})
    completed = set(state.get("completed_source_ids", coverage.get("completed_property_node_ids", []))) - reopened
    return _ResumeCheckpoint(
        base=base,
        schema_text=state.get("schema_text", schema_path.read_text()),
        schema_atoms=schema_atoms,
        stage1_attributions=[AttributionDecision(**x) for x in _read_json(base / "stage1" / "attribution_decisions.json", [])],
        stage1_decisions=stage1_decisions,
        approved_schema_atoms=approved_schema,
        property_atoms=proposed,
        stage2_attributions=[AttributionDecision(**x) for x in saved("attributions", "stage2/attribution_decisions.json", [])],
        stage2_decisions=decisions,
        approved_property_atoms=approved,
        completed_property_node_ids=completed,
        schema_gaps=_read_json(base / "stage1_5" / "schema_gaps.json", []),
        schema_gap_repairs=_read_json(base / "stage1_5" / "schema_gap_repairs.json", []),
        verification_logs=logs,
        reopened_source_node_ids=reopened,
        pending_properties=[(from_dict(PropertyAtom, atom), batch) for atom, batch in state.get("pending_properties", [])],
        active_source_id=state.get("active_source_id"),
    )


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text())


def _load_stage1_atom(item: dict[str, Any]) -> Stage1AtomT:
    if "field_name" in item and "on_entity" in item:
        return from_dict(AttributeAtom, item)
    if "principal_types" in item or "resource_types" in item or "context_attributes" in item:
        return from_dict(ActionAtom, item)
    if "cedar_type" in item:
        return from_dict(TypeAliasAtom, item)
    return from_dict(EntityAtom, item)


def _approved_stage1_atoms(
    proposed_atoms: list[Stage1AtomT],
    decisions: list[AtomDecision],
) -> list[Stage1AtomT]:
    by_name = {atom.name: atom for atom in proposed_atoms}
    approved: list[Stage1AtomT] = []
    seen: set[str] = set()
    for decision in decisions:
        if decision.action != "approve" or decision.atom_name in seen:
            continue
        atom = by_name.get(decision.atom_name)
        if atom is not None:
            approved.append(atom)
            seen.add(decision.atom_name)
    return approved


def _approved_schema_repair_atoms(path: Path) -> list[Stage1AtomT]:
    repairs = _read_json(path, [])
    approved: list[Stage1AtomT] = []
    seen: set[str] = set()
    if not isinstance(repairs, list):
        return approved
    for repair in repairs:
        for raw_atom in repair.get("approved_atoms", []) if isinstance(repair, dict) else []:
            atom = _load_stage1_atom(raw_atom)
            if atom.name not in seen:
                approved.append(atom)
                seen.add(atom.name)
    return approved


def _normalize_property_proposals(result: PropertyProposalResult) -> list[PropertyAtom]:
    """Normalize old single-atom and new bundle proposers into a list."""
    if result is None:
        return []
    if isinstance(result, PropertyAtom):
        return [result]
    return [atom for atom in result if isinstance(atom, PropertyAtom)]


def _ground_in_condition(atom: PropertyAtom, node: Any, taken: set[str]) -> PropertyAtom:
    """Tie an atom to its condition node, durably, under a unique name."""
    attach_source_ids(atom, [node.id])
    if node.id not in atom.source_excerpt:
        atom.source_excerpt = f"[source_id: {node.id}] {atom.source_excerpt}".strip()
    if atom.name in taken:
        base = f"{atom.name}__{re.sub(r'[^A-Za-z0-9_]+', '_', atom.action) or 'scope'}"
        atom.name = base if base not in taken else f"{base}__p{node.ordinal:04d}"
    taken.add(atom.name)
    return atom


def _check_against_map(intent_map: IntentMap, atom: PropertyAtom, node: Any) -> None:
    """Fail an atom whose kind or scope the map does not allow for its node."""
    issue = condition_atom_issue(intent_map, atom, node.id)
    if issue:
        atom.symbolic_verified = False
        atom.symbolic_verification_log = [
            *atom.symbolic_verification_log,
            f"map-scope: FAILED ({issue})",
        ]


def _map_completion_blocker(intent_map: IntentMap, node: Any, approved: list[PropertyAtom]) -> str | None:
    """A condition is solved only when every scope it applies to has an approved atom."""
    missing = intent_map.unsolved_scopes(node.id, approved)
    if not missing:
        return None
    scopes = "; ".join(
        f"{s.id} ({s.principal_type} / {s.action} / {s.resource_type})" for s in missing
    )
    return (
        "This requirement has no approved condition atom yet for scope(s) "
        f"{scopes}. Propose one condition atom for each."
    )


def _policy_audit_decisions(decisions: list[AtomDecision], node_id: str) -> list[AtomDecision]:
    """Earlier policy-audit findings on this sentence, which a resumed run must show its writer."""
    return [
        d for d in decisions
        if (d.edit_delta or {}).get("policy_audit") and node_id in ((d.edit_delta or {}).get("source_ids") or [])
    ]


def _attempts_exhausted(attempts: dict[str, int], node: Any) -> bool:
    attempts[node.id] = attempts.get(node.id, 0) + 1
    return attempts[node.id] >= MAX_CONDITION_ATTEMPTS


def _map_stop_notes(intent_map: IntentMap, source_doc: Any, approved: list[PropertyAtom]) -> list[str]:
    status = intent_map.status(approved)
    text = {node.id: node.text for node in source_doc.nodes}
    blocked = status["blocking_conditions"]
    return [
        f"Stopped before synthesis: {len(blocked)} requirement(s) in the intent map "
        "have no approved condition atom, so the plan would be incomplete. "
        "Blocked: " + "; ".join(f"[{n}] {text.get(n, '')}" for n in blocked[:12]),
    ]


def _check_safety_in_slice(
    intent_map: IntentMap,
    atom: PropertyAtom,
    node: Any,
    approved: list[PropertyAtom],
    schema_path: Path,
    workdir: Path,
) -> None:
    """Re-check a condition atom that can raise a runtime error alone.

    A requirement such as an elapsed-time window may overflow on its own while
    an earlier condition of its slice (a range check) rules those values out.
    Floors put such an atom after the slice's other conditions, and Cedar's &&
    stops at the first false conjunct, so the atom is checked the same way:
    after the approved conditions that come before it, in every slice it joins.
    """
    log = atom.symbolic_verification_log or []
    failed = [line for line in log if line.startswith("never-errors: FAILED")]
    if atom.constraint_type != "condition" or not failed:
        return
    order = {s.node_id: i for i, s in enumerate(intent_map.sentences)}
    grounded = intent_map.grounding(approved)
    workdir.mkdir(parents=True, exist_ok=True)
    checked = False
    for scope in intent_map.scopes_for_node(node.id):
        if not atom_fits_scope(atom, scope):
            continue
        for sl in intent_map.scope_slices(scope.id):
            members = intent_map.slice_conditions(sl.id)
            if node.id not in members:
                continue
            guards = [
                grounded[(n, scope.id)]
                for n in sorted(members, key=lambda n: order.get(n, 0))
                if order.get(n, 0) < order.get(node.id, 0)
                and (n, scope.id) in grounded
                and not needs_slice_guard(grounded[(n, scope.id)])
            ]
            if not guards:
                return
            merged = merge_conditions(scope, [*guards, atom], cedar_path=CEDAR_PATH)
            check = _check_never_errors(
                replace(atom, name=f"{atom.name}__{sl.id}", reference_cedar=merged),
                str(schema_path),
                workdir,
            )
            if not check.passed:
                return
            checked = True
    if checked:
        atom.symbolic_verification_log = [GUARDED_BY_SLICE if line in failed else line for line in log]
        atom.symbolic_verified = not any("FAILED" in line for line in atom.symbolic_verification_log)


def _dead_slice_floors(
    derived: list[PropertyAtom],
    schema_path: Path,
    workdir: Path,
    *,
    intent_map: IntentMap | None = None,
    approved: list[PropertyAtom] | None = None,
) -> list[dict[str, Any]]:
    """Slices whose conditions contradict each other, or that can raise a runtime error.

    For a contradiction, the problem names the fewest approved conditions that
    still contradict each other (each is left out in turn and kept out when
    the rest still contradict), so the feedback loop rewrites those, not the
    whole slice. A runtime error names every condition of the slice.
    """
    problems: list[dict[str, Any]] = []
    workdir.mkdir(parents=True, exist_ok=True)
    members: dict[str, tuple[Any, list[PropertyAtom]]] = {}
    if intent_map is not None:
        grounded = intent_map.grounding(approved or [])
        for scope in intent_map.scopes:
            for sl in intent_map.scope_slices(scope.id):
                atoms = [grounded[(n, scope.id)] for n in intent_map.slice_conditions(sl.id)
                         if (n, scope.id) in grounded]
                members[f"floor__{safe_id(scope.id)}__{safe_id(sl.id)}"] = (scope, atoms)

    def denies_all(atom: PropertyAtom, cedar: str, tag: str) -> tuple[bool, str]:
        path = workdir / f"{atom.name}{tag}.cedar"
        path.write_text(cedar)
        return _run_symcc(
            str(schema_path),
            atom.principal_types[0],
            atom.action,
            atom.resource_types[0],
            "always-denies",
            ["--policies", str(path)],
        )

    for atom in derived:
        if atom.constraint_type != "floor":
            continue
        scope, atoms = members.get(atom.name, (None, []))
        denies, output = denies_all(atom, atom.reference_cedar, "")
        if _is_symcc_tool_error(output):
            problems.append({"floor": atom.name, "kind": "tool_error", "atoms": [],
                             "detail": f"{atom.name}: the verifier could not check this slice: {output[:300]}"})
        elif denies:
            core = list(atoms)
            for candidate in list(core):
                rest = [a for a in core if a is not candidate]
                if not rest or scope is None:
                    continue
                still, out = denies_all(atom, merge_conditions(scope, rest, cedar_path=CEDAR_PATH), "__core")
                if still and not _is_symcc_tool_error(out):
                    core = rest
            names = [a.name for a in core]
            problems.append({
                "floor": atom.name, "kind": "contradiction", "atoms": names,
                "detail": f"{atom.name}: its conditions contradict each other, so no request of "
                "this slice can be allowed" + (f" ({', '.join(names)} cannot all hold)." if names else "."),
            })
        safety = _check_never_errors(atom, str(schema_path), workdir)
        if not safety.passed:
            problems.append({"floor": atom.name, "kind": "runtime_error", "atoms": [a.name for a in atoms],
                             "detail": f"{atom.name}: its conditions together can raise a runtime error: "
                                       f"{safety.detail[:300]}"})
    return problems


def _source_node_completion_blocker(
    focus_node_ids: list[str],
    approved_atoms: list[PropertyAtom],
) -> str | None:
    """Return a reason if a source node cannot be marked property-complete.

    This is deliberately structural. It does not infer intent from English
    keywords. Once HITL/AITL has accepted a floor for a source node, that node
    represents a bounded grant and must also expose a same-action safety side
    before Stage 2 can call the source node covered. The safety side may be a
    ceiling, disjointness, or rate limit atom. Without this guard the model can
    stop after a plausible positive permission and leave synthesis free to
    over-permit around it.
    """

    focus_ids = set(focus_node_ids)
    if not focus_ids:
        return None
    local_atoms = [
        atom
        for atom in approved_atoms
        if focus_ids.intersection(atom_source_ids(atom))
    ]
    floors = [atom for atom in local_atoms if atom.constraint_type == "floor" and atom.action]
    if not floors:
        return None
    safety_actions = {
        atom.action
        for atom in local_atoms
        if atom.action and atom.constraint_type in {"ceiling", "disjointness", "rate_limit"}
    }
    missing = [atom for atom in floors if atom.action not in safety_actions]
    if not missing:
        return None
    names = ", ".join(atom.name for atom in missing[:5])
    actions = ", ".join(sorted({atom.action for atom in missing}))
    return (
        "Source-node coverage is incomplete: approved floor atom(s) "
        f"{names} for action(s) {actions} have no same-source same-action "
        "ceiling, disjointness, or rate-limit safety atom yet. Propose the "
        "missing bounded-grant safety side before returning an empty atom list."
    )


def _approved_property_atoms_for_resume(
    proposed_atoms: list[PropertyAtom],
    decisions: list[AtomDecision],
    verification_logs: dict[str, list[str]],
) -> tuple[list[PropertyAtom], list[AtomDecision], set[str]]:
    """Trust approved properties unless the prior session recorded real invalidity.

    Older sessions could contain user-approved atoms whose Cedar body failed
    type checking. Resuming those as approved target constraints poisons
    synthesis. A bare ``symbolic_verified=false`` is not enough evidence,
    though: earlier runs often stored that value when the verifier never ran or
    the log was not persisted. We reopen only when the recorded log shows a
    concrete Cedar/type error. Verifier setup failures are environment problems,
    not intent rejections.
    """
    by_name = {atom.name: atom for atom in proposed_atoms}
    approved: list[PropertyAtom] = []
    rewritten_decisions: list[AtomDecision] = []
    reopened_source_node_ids: set[str] = set()
    seen_approved: set[str] = set()

    for decision in decisions:
        if decision.action != "approve":
            rewritten_decisions.append(decision)
            continue
        atom = by_name.get(decision.atom_name)
        if atom is None:
            rewritten_decisions.append(decision)
            continue
        if _resume_log_is_invalid_property(verification_logs.get(decision.atom_name, [])):
            reopened_source_node_ids.update(source_ids_from_text(atom.source_excerpt))
            rewritten_decisions.append(
                AtomDecision(
                    atom_name=decision.atom_name,
                    action="reject",
                    reason=(
                        "resume audit: this property had been approved by intent review, "
                        "but the recorded Cedar/type check failed, so AutoCedar must "
                        "repair or repropose it before synthesis."
                    ),
                    edit_delta={"original_resume_decision": to_dict(decision)},
                    intent_acknowledged_by_user=decision.intent_acknowledged_by_user,
                    symbolic_verified=False,
                ),
            )
            continue
        if decision.atom_name not in seen_approved:
            atom.intent_acknowledged_by_user = (
                decision.intent_acknowledged_by_user
            )
            atom.symbolic_verified = decision.symbolic_verified
            approved.append(atom)
            seen_approved.add(decision.atom_name)
        rewritten_decisions.append(decision)
    return approved, rewritten_decisions, reopened_source_node_ids


def _resume_log_is_invalid_property(log: list[str]) -> bool:
    text = "\n".join(log).lower()
    if not text:
        return False
    setup_markers = (
        "verifier setup",
        "cannot run `symcc`",
        "analyze feature",
        "solver not found",
        "failed to start",
        "unexpected argument",
        "--principal-type",
        "--cvc5-path",
    )
    if any(marker in text for marker in setup_markers):
        return False
    invalid_markers = (
        "type-correct: failed",
        "cedar validate",
        "failed to parse",
        "failed to resolve",
        "validation failed",
        "expected entity uid",
        "schema/type check: failed",
    )
    return any(marker in text for marker in invalid_markers)



def _draft_from_approved_schema_atoms(atoms: list[Stage1AtomT]) -> SchemaDraft:
    draft = SchemaDraft()
    for atom in atoms:
        _route_into_schema_draft(atom, draft)
    return draft


def _repair_named_prior_property(
    *,
    spec_text: str,
    schema_path: Path,
    current_atom: PropertyAtom,
    repair_plan: PropertyRepairPlan,
    plan: VerificationPlanDraft,
    approved_property_names: set[str],
    prior_repairs_attempted: set[str],
    repair_property_atom: PropertyRepairer,
    review_atom: AtomReviewer,
    decisions: list[AtomDecision],
    session: Session,
    verification_logs: dict[str, list[str]],
) -> bool:
    """Repair the exact prior property selected by the repair planner."""
    prior_name = (repair_plan.target_atom or "").strip()
    if not prior_name:
        return False
    if prior_name in prior_repairs_attempted:
        return False
    prior_index = next(
        (i for i, atom in enumerate(plan.properties) if atom.name == prior_name),
        None,
    )
    if prior_index is None:
        return False
    prior_repairs_attempted.add(prior_name)
    prior_atom = plan.properties[prior_index]
    other_atoms = [
        atom
        for i, atom in enumerate(plan.properties)
        if i != prior_index
    ]
    replacement = repair_property_atom(
        spec_text,
        str(schema_path),
        prior_atom,
        repair_plan.repair_instruction or repair_plan.reason,
        other_atoms,
    )
    if replacement is None:
        return False
    # The replacement revises the prior atom, so it grounds the prior's
    # requirement, not the one whose packet asked for the repair.
    replacement = attach_source_ids(
        replace(replacement, source_excerpt=prior_atom.source_excerpt),
        atom_source_ids(prior_atom),
    )
    replacement = _align_repaired_property_atom(
        rejected_atom=prior_atom,
        replacement=replacement,
        reason=repair_plan.repair_instruction or repair_plan.reason,
    )
    symbolic_verify_atom(replacement, str(schema_path), prior_atoms=other_atoms)
    verification_logs[replacement.name] = list(replacement.symbolic_verification_log)
    reviewed_replacement, repair_decision = _normalize_review_result(
        replacement,
        review_atom(replacement),
    )
    repair_decision.edit_delta.setdefault(
        "repaired_prior_for_consistency_conflict",
        {
            "prior_atom": prior_atom.name,
            "current_atom": current_atom.name,
            "reason": repair_plan.reason,
            "repair_instruction": repair_plan.repair_instruction,
        },
    )
    repair_decision.symbolic_verified = getattr(
        reviewed_replacement,
        "symbolic_verified",
        False,
    )
    decisions.append(repair_decision)
    session.write_stage2_decisions(decisions)
    if repair_decision.action != "approve" or not isinstance(reviewed_replacement, PropertyAtom):
        return False
    reviewed_replacement.intent_acknowledged_by_user = (
        repair_decision.intent_acknowledged_by_user
    )
    plan.properties[prior_index] = reviewed_replacement
    approved_property_names.discard(prior_atom.name)
    approved_property_names.add(reviewed_replacement.name)
    session.write_stage2_approved_atoms(plan.properties)
    return True


def _repair_schema_gap_and_validate(
    *,
    spec_text: str,
    schema_text: str,
    schema_path: Path,
    gap: dict[str, Any],
    session: Session,
    review_atom: AtomReviewer,
    propose_schema_atoms: SchemaProposer | None,
    fix_schema: SchemaFixer | None,
    draft: SchemaDraft | None,
    approved_schema_atoms: list[Stage1AtomT],
    approved_schema_names: set[str],
    repair_records: list[dict[str, Any]],
) -> str | None:
    """Repair a Stage 2 schema gap through the Stage 1 HITL atom path.

    A schema gap means the property reviewer found real policy intent that the
    current schema cannot express. The right response is not to continue with a
    weakened property; it is to ask for missing schema atoms, review those atoms,
    apply only approved repairs, validate the schema, and then let Stage 2 ask
    for the next property against the repaired schema.
    """
    if propose_schema_atoms is None:
        return None

    repair_spec = _schema_gap_repair_spec(spec_text, schema_text, gap)
    repair_record = next((record for record in reversed(repair_records)
                          if record.get("gap") == gap
                          and not record.get("schema_validation")), None)
    if repair_record is not None:
        proposed_atoms = [_load_stage1_atom(item) for item in repair_record["proposed_atoms"]]
    else:
        proposed_atoms = [
            attach_source_ids(atom, source_ids_from_text(repair_spec))
            for atom in propose_schema_atoms(repair_spec)
        ]
        repair_record = {
            "gap": gap,
            "proposed_atoms": [to_dict(atom) for atom in proposed_atoms],
            "decisions": [], "approved_atoms": [], "schema_validation": [],
        }
        repair_records.append(repair_record)
    session.write_stage1_5_schema_gap_repairs(repair_records)
    if not proposed_atoms:
        return None

    _notify_review_stage(review_atom, "Schema repair review", len(proposed_atoms))
    approved_repairs = [_load_stage1_atom(item) for item in repair_record["approved_atoms"]]
    _prefetch_reviews(review_atom, proposed_atoms[len(repair_record["decisions"]):])
    for atom in proposed_atoms[len(repair_record["decisions"]):]:
        reviewed_atom, decision = _normalize_review_result(atom, review_atom(atom))
        repair_record["decisions"].append(to_dict(decision))
        if decision.action != "approve":
            session.write_stage1_5_schema_gap_repairs(repair_records)
            continue
        approved_repairs.append(reviewed_atom)
        approved_schema_atoms.append(reviewed_atom)
        approved_schema_names.add(reviewed_atom.name)
        repair_record["approved_atoms"].append(to_dict(reviewed_atom))
        session.write_stage1_5_schema_gap_repairs(repair_records)
    _notify_review_stage_complete(
        review_atom,
        "Schema repair review",
        [AtomDecision(**d) for d in repair_record["decisions"]],
    )
    session.write_stage1_5_schema_gap_repairs(repair_records)

    if not approved_repairs:
        return None

    if draft is not None:
        for atom in approved_repairs:
            _route_into_schema_draft(atom, draft)

    # Apply the repair to the schema as it stands. Recomposing the draft would
    # drop what the schema fixer added when the schema was first built (types
    # it declared after a validation error), so the draft is only a fallback.
    amended_schema = apply_schema_atoms_to_text(schema_text, approved_repairs)
    if amended_schema is not None:
        schema_path.write_text(amended_schema)
        schema_ok, schema_error = cedar_validate_schema(schema_path)
        repair_record["schema_validation"] = [
            {
                "attempt_number": 1,
                "schema_text": amended_schema,
                "validator_passed": schema_ok,
                "validator_error": "" if schema_ok else schema_error,
                "llm_was_called": False,
                "schema_override": draft is None,
                "schema_gap_repair": True,
            },
        ]
        session.write_stage1_schema_validation(repair_record["schema_validation"])
        session.write_stage1_5_schema_gap_repairs(repair_records)
        if schema_ok:
            session.write_stage1_final_schema(amended_schema)
            return amended_schema
        schema_path.write_text(schema_text)
    if draft is None:
        if amended_schema is None:
            repair_record["schema_validation"] = [
                {
                    "attempt_number": 1,
                    "schema_text": schema_text,
                    "validator_passed": False,
                    "validator_error": (
                        "approved schema repair atoms could not be applied "
                        "deterministically to the supplied schema"
                    ),
                    "llm_was_called": False,
                    "schema_override": True,
                    "schema_gap_repair": True,
                },
            ]
            session.write_stage1_5_schema_gap_repairs(repair_records)
        return None

    validation = compose_and_validate(
        draft,
        schema_path,
        llm=_SchemaFixAdapter(fix_schema) if fix_schema is not None else None,
        spec_text=spec_text,
    )
    validation_log = [
        {
            "attempt_number": attempt.attempt_number,
            "schema_text": attempt.schema_text,
            "validator_passed": attempt.validator_passed,
            "validator_error": attempt.validator_error,
            "llm_was_called": attempt.llm_was_called,
            "schema_override": False,
            "schema_gap_repair": True,
        }
        for attempt in validation.attempts
    ]
    lost = (
        sorted(schema_declarations(schema_text, cedar_path=CEDAR_PATH)
               - schema_declarations(validation.schema_text, cedar_path=CEDAR_PATH))
        if validation.succeeded
        else []
    )
    if lost:
        # A draft that never held what the schema fixer declared recomposes
        # into a valid schema without it; that is not a repair.
        validation_log.append({
            "attempt_number": len(validation_log) + 1,
            "schema_text": validation.schema_text,
            "validator_passed": False,
            "validator_error": "the recomposed schema drops declarations: " + ", ".join(lost),
            "llm_was_called": False,
            "schema_override": False,
            "schema_gap_repair": True,
        })
    repair_record["schema_validation"] = list(repair_record.get("schema_validation") or []) + validation_log
    session.write_stage1_schema_validation(validation_log)
    session.write_stage1_5_schema_gap_repairs(repair_records)
    if not validation.succeeded or lost:
        schema_path.write_text(schema_text)
        return None
    session.write_stage1_final_schema(validation.schema_text)
    return validation.schema_text


def _complete_schema_for_map(
    *,
    intent_map: IntentMap,
    source_doc: Any,
    spec_text: str,
    schema_text: str,
    schema_path: Path,
    session: Session,
    review_atom: AtomReviewer,
    propose_schema_atoms: SchemaProposer,
    nodes: list[str] | None = None,
    note: str = "",
) -> str:
    """Noisy mode: add the fields the mapped requirements need, once, before Stage 2.

    Stage 1 builds the schema from the whole document, noise included, and
    can miss a field a requirement needs (a context flag, a set of courses).
    With the schema fixed in Stage 2, such a requirement could only be
    dropped. So the model reads the mapped requirements in batches and names
    the missing entity attributes and action context fields; each is reviewed
    and added on its own if Cedar validates the result. New entity types and
    actions are not added here: the map has already settled which requests
    exist. Records go to ``stage1_5/schema_completion.json``.

    With ``nodes``, it asks once more for those requirements only, with
    ``note`` (the Cedar error of an atom that used a field the schema lacks);
    such records go to ``stage1_5/schema_completion_late.json``.
    """
    late = nodes is not None
    record_path = session.base / "stage1_5" / (
        "schema_completion_late.json" if late else "schema_completion.json"
    )
    saved = _read_json(record_path, {})
    if saved.get("done") and not late:
        # Already run (a resumed session): the schema in hand includes its
        # fields and any added later, so keep it rather than the saved copy.
        return schema_text
    text = {node.id: node.text for node in source_doc.nodes}
    if nodes is None:
        nodes = [n for n in intent_map.condition_node_ids(source_doc) if intent_map.scopes_for_node(n)]
    actions = {action for _, action, _ in schema_triples(schema_text, cedar_path=CEDAR_PATH)}
    batches: list[dict[str, Any]] = list(saved.get("batches", [])) if late else []
    _notify_review_stage(review_atom, "Schema completion review", None)
    for start in range(0, len(nodes), SCHEMA_COMPLETION_BATCH):
        batch = nodes[start:start + SCHEMA_COMPLETION_BATCH]
        lines = [
            f"- [{n}] {text.get(n, '')} (scopes: "
            + "; ".join(f"{s.principal_type} / {s.action} / {s.resource_type}" for s in intent_map.scopes_for_node(n))
            + ")"
            for n in batch
        ]
        request = _schema_completion_spec(spec_text, schema_text, lines, note)
        proposed = [attach_source_ids(atom, batch) for atom in propose_schema_atoms(request)]
        record: dict[str, Any] = {"requirements": batch, "proposed": [to_dict(a) for a in proposed],
                                  "decisions": [], "added": [], "skipped": []}
        # Each field is still added on its own, after Cedar validates the
        # schema with it; only the review of the batch's fields is one call.
        _prefetch_reviews(review_atom, [
            a for a in proposed
            if isinstance(a, AttributeAtom) or (isinstance(a, ActionAtom) and _bare_action_name(a.name) in actions)
        ])
        for atom in proposed:
            if isinstance(atom, ActionAtom) and _bare_action_name(atom.name) not in actions:
                record["skipped"].append({"atom": atom.name, "why": "new action"})
                continue
            if not isinstance(atom, (AttributeAtom, ActionAtom)):
                record["skipped"].append({"atom": atom.name, "why": f"not a field ({type(atom).__name__})"})
                continue
            reviewed, decision = _normalize_review_result(atom, review_atom(atom))
            record["decisions"].append(to_dict(decision))
            if decision.action != "approve":
                continue
            patched = apply_schema_atoms_to_text(schema_text, [reviewed])
            if patched is None:
                record["skipped"].append({"atom": atom.name, "why": "could not be added to the schema text"})
                continue
            schema_path.write_text(patched)
            ok, error = cedar_validate_schema(schema_path)
            if not ok:
                schema_path.write_text(schema_text)
                record["skipped"].append({"atom": atom.name, "why": error[:500]})
                continue
            schema_text = patched
            record["added"].append(atom.name)
        batches.append(record)
        write_json(record_path, {"done": False, "batches": batches, "schema_text": schema_text})
    write_json(record_path, {"done": True, "batches": batches, "schema_text": schema_text})
    session.write_stage1_final_schema(schema_text)
    return schema_text


_UNDECLARED_FIELD = re.compile(r"attribute\s+`[^`]+`.*?not\s+found|unknown attribute|has no attribute", re.S)


def _undeclared_has_fields(cedar: str, schema_text: str) -> list[str]:
    """Attributes that ``X has f`` tests in ``cedar`` but X's type does not declare.

    Cedar answers per entity type: reading ``X.f`` in the same scope fails with
    "not found" exactly when X's type has no attribute ``f``.
    """
    head = re.match(r"\s*(permit|forbid)\s*\(.*?\)\s*(?=when|unless)", cedar, re.S)
    tests = re.findall(r"([A-Za-z_][A-Za-z0-9_.]*)\s+has\s+([A-Za-z_][A-Za-z0-9_]*)", cedar)
    if head is None or not tests:
        return []
    missing: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        schema_file = Path(tmp) / "schema.cedarschema"
        schema_file.write_text(schema_text)
        for receiver, field_name in dict.fromkeys(tests):
            probe = Path(tmp) / "probe.cedar"
            probe.write_text(f"{head.group(0)} when {{ {receiver}.{field_name} == {receiver}.{field_name} }};\n")
            result = subprocess.run(
                [CEDAR_PATH, "validate", "--schema", str(schema_file), "--policies", str(probe)],
                capture_output=True, text=True, timeout=60,
            )
            if result.returncode != 0 and _UNDECLARED_FIELD.search(result.stdout + result.stderr):
                missing.append(f"{receiver}.{field_name}")
    return missing


def _undeclared_field_error(atom: PropertyAtom, schema_text: str = "") -> str:
    """The type-check failure of an atom that used a field the schema lacks, if any.

    Cedar does not reject ``e has f`` for an attribute ``f`` the schema never
    declares: the test is false, so the condition is vacuous instead. That is
    the same missing field, so it is reported the same way.
    """
    log = [str(line) for line in atom.symbolic_verification_log or []]
    for line in log:
        if "type-correct: FAILED" in line and _UNDECLARED_FIELD.search(line):
            return line[:1500]
    if schema_text and any("vacuous" in line or "never matches" in line for line in log):
        missing = _undeclared_has_fields(atom.reference_cedar or "", schema_text)
        if missing:
            return ("The condition tests `has " + "`, `has ".join(missing) + "`, but the schema declares no such "
                    "attribute, so the test is always false and the condition never holds. The schema needs the "
                    "field: " + ", ".join(missing) + ".")
    return ""


def _keep_unconditional_slice(
    intent_map: IntentMap,
    source_doc: Any,
    scope: Any,
    sl: Any,
    others: list[Any],
    review_atom: AtomReviewer,
    answers: list[dict[str, Any]],
) -> bool:
    """Ask the reviewer whether a slice with no condition is a real permission."""
    text = {node.id: node.text for node in source_doc.nodes}
    question = SliceQuestion(
        scope=scope,
        sentences=[text.get(n, n) for n in intent_map.slice_conditions(sl.id)
                   if n not in intent_map.restrictions(scope.id)],
        other_slices=[
            f"{o.summary or o.id}: " + " AND ".join(
                text.get(n, n) for n in intent_map.slice_conditions(o.id)
                if n not in intent_map.restrictions(scope.id)
            )
            for o in others
        ],
        outline=intent_map.outline,
    )
    _, decision = _normalize_review_result(question, review_atom(question))
    keep = decision.action == "approve"
    answers.append({
        "scope_id": scope.id,
        "slice": sl.id,
        "keep": keep,
        "reason": decision.reason or (decision.edit_delta or {}).get("model_review", ""),
    })
    return keep


def _no_condition_nodes(
    proposed: list[PropertyAtom], decisions: list[AtomDecision], approved: list[PropertyAtom],
) -> set[str]:
    """Requirements whose every proposed atom said `when { true }` and was rejected by model review.

    Writer and reviewer then agree the sentence adds no condition; they differ
    only on whether it needs an atom at all ("not an access-control
    sentence"), so it can leave the map without changing what is allowed.
    """
    model_rejected = {
        d.atom_name for d in decisions
        if d.action == "reject" and (d.reason or "").startswith("Model review")
    }
    by_node: dict[str, list[PropertyAtom]] = {}
    for atom in proposed:
        for node_id in atom_source_ids(atom):
            by_node.setdefault(node_id, []).append(atom)
    solved = {node_id for atom in approved for node_id in atom_source_ids(atom)}
    return {
        node_id for node_id, atoms in by_node.items()
        if node_id not in solved
        and all(_states_no_condition(a.reference_cedar) and a.name in model_rejected for a in atoms)
    }


def _bare_action_name(name: str) -> str:
    return name.split("::")[-1].strip('"')


def _schema_completion_spec(
    spec_text: str, schema_text: str, requirements: list[str], note: str = "",
) -> str:
    return (
        f"{spec_text}\n\n"
        "<schema_completion>\n"
        "AutoCedar has mapped the access-control requirements below. Each one "
        "must be written as a Cedar condition on its scope's principal, "
        "resource, and request context, using only what the schema declares.\n\n"
        "Requirements:\n" + "\n".join(requirements) + "\n\n"
        + (f"A condition written for this requirement failed Cedar validation:\n{note}\n\n" if note else "")
        + "Current Cedar schema:\n"
        f"```cedarschema\n{schema_text}\n```\n\n"
        "Propose ONLY the schema atoms these requirements still need: an "
        "AttributeAtom for a missing field on an existing entity, or an "
        "ActionAtom with an existing action's name that adds request context "
        "attribute(s). Do not add entity types or actions, and do not repeat "
        "what the schema already declares. Use types the schema already has. "
        "If a requirement can be written with the declared fields, propose "
        "nothing for it. Declared fields write a requirement only when they "
        "record what it requires: a nearby check does not count (a notice is "
        "not the openness of the items it concerns). A confirmation, notice, or "
        "extra security check that must come before an action needs a context "
        "field on that action that records it. Return an empty list if nothing "
        "is missing.\n"
        "</schema_completion>\n"
    )


def _schema_gap_repair_spec(
    spec_text: str,
    schema_text: str,
    gap: dict[str, Any],
) -> str:
    if gap.get("stage") == "intent_map":
        lead = (
            "AutoCedar is building the intent map. The map needs requests that "
            "the current schema does not declare.\n\n"
            f"Map reason: {gap.get('reason', '')}\n\n"
        )
    else:
        lead = (
            "AutoCedar is in Stage 2 property review. The human rejected a "
            "property atom because the current schema cannot express a named "
            "requirement boundary.\n\n"
            f"Rejected property atom: {gap.get('atom_name', '')}\n"
            f"HITL reason: {gap.get('reason', '')}\n\n"
        )
    return (
        f"{spec_text}\n\n"
        "<schema_gap_repair>\n"
        f"{lead}"
        "Current Cedar schema:\n"
        f"```cedarschema\n{schema_text}\n```\n\n"
        "Propose ONLY the missing Stage 1 schema atom(s) required to express "
        "this gap. Do not repeat the whole schema. If an existing entity needs "
        "a new field, emit an AttributeAtom for that entity. If an existing "
        "action needs new request context, emit an ActionAtom with the same "
        "action name and the additional context attribute(s). Keep the repair "
        "minimal and reviewable.\n\n"
        "If the rejected boundary is cross-cutting, repair the class of "
        "affected actions in one batch instead of only the rejected action. "
        "For example, if the approved source text requires a common request "
        "context or relationship field across several protected actions, emit "
        "the minimal atoms that add that generic hook to those actions. Still "
        "keep each emitted atom individually reviewable.\n"
        "</schema_gap_repair>\n"
    )


def _route_into_schema_draft(atom: Stage1AtomT, draft: SchemaDraft) -> None:
    """Insert an approved Stage 1 atom into the right SchemaDraft slot."""
    if isinstance(atom, EntityAtom):
        existing = draft.entities.get(atom.name)
        if existing is None:
            draft.entities[atom.name] = atom
        else:
            existing.members_of = list(dict.fromkeys(existing.members_of + atom.members_of))
            if atom.enum_values is not None:
                existing.enum_values = atom.enum_values
            existing.attributes.update(atom.attributes)
    elif isinstance(atom, ActionAtom):
        existing = draft.actions.get(atom.name)
        if existing is None:
            draft.actions[atom.name] = atom
        else:
            existing.principal_types = list(
                dict.fromkeys(existing.principal_types + atom.principal_types),
            )
            existing.resource_types = list(
                dict.fromkeys(existing.resource_types + atom.resource_types),
            )
            existing.context_attributes.update(atom.context_attributes)
            existing.parent_groups = list(
                dict.fromkeys(existing.parent_groups + atom.parent_groups),
            )
    elif isinstance(atom, TypeAliasAtom):
        draft.type_aliases[atom.name] = atom
    elif isinstance(atom, AttributeAtom):
        # Attribute atoms are owned by an entity; route them in.
        owner = draft.entities.get(atom.on_entity)
        if owner is not None:
            owner.attributes[atom.field_name] = atom
        # If owner not found, the atom is dropped. The decision log remains
        # reviewable, and the schema atomizer prompt asks for entity-first
        # ordering.


class _SchemaFixAdapter:
    """Adapter object matching ``compose_and_validate``'s LLM seam."""

    def __init__(self, fix_schema: SchemaFixer) -> None:
        self._fix_schema = fix_schema

    def fix_schema(
        self,
        *,
        schema_text: str,
        cedar_error_message: str,
        spec_text: str,
    ) -> str:
        return self._fix_schema(schema_text, cedar_error_message, spec_text)


def _normalize_review_result(atom: Any, review_result: Any) -> tuple[Any, AtomDecision]:
    """Accept either an AtomDecision or a ReviewedAtom-like object.

    The terminal UI returns ``ReviewedAtom(atom=..., decision=...)`` so edits
    and LLM replacements can flow into composition. Older tests and batch
    callers return an ``AtomDecision`` directly; keep that path unchanged.
    """
    if isinstance(review_result, AtomDecision):
        return atom, review_result
    reviewed_atom = getattr(review_result, "atom", None)
    decision = getattr(review_result, "decision", None)
    if reviewed_atom is not None and isinstance(decision, AtomDecision):
        return reviewed_atom, decision
    raise TypeError(
        "review_atom must return AtomDecision or an object with "
        "`atom` and `decision: AtomDecision` fields",
    )


def _prefetch_reviews(review_atom: AtomReviewer, atoms: list[Any]) -> None:
    """Let a reviewer that can judge several atoms in one call do so before they are asked one by one."""
    prefetch = getattr(review_atom, "prefetch", None)
    if callable(prefetch) and len(atoms) > 1:
        prefetch(list(atoms))


def _prefetch_bundle_reviews(
    review_atom: AtomReviewer,
    atoms: list[PropertyAtom],
    *,
    intent_map: IntentMap,
    node: Any,
    approved: list[PropertyAtom],
    schema_path: Path,
    workdir: Path,
) -> None:
    """Review a requirement's condition atoms (one per scope) in one call.

    Copies of the atoms get the same checks the loop runs before review, so
    each stored review is for the atom exactly as the loop later asks about
    it; an atom whose checks come out differently is reviewed on its own.
    """
    if not callable(getattr(review_atom, "prefetch", None)) or len(atoms) < 2:
        return
    copies = []
    for atom in atoms:
        c = copy.deepcopy(atom)
        symbolic_verify_atom(c, str(schema_path), prior_atoms=approved)
        _check_against_map(intent_map, c, node)
        _check_safety_in_slice(intent_map, c, node, approved, schema_path, workdir)
        copies.append(c)
    _prefetch_reviews(review_atom, copies)


# Cedar checks of one atom on its own: when one fails and the schema cannot
# change, the only repair is to rewrite that atom, so no planner call is needed.
_SINGLE_ATOM_CHECKS = {
    "type-correct", "typed-scope", "condition-shape", "identity-consistency", "satisfiable",
    "never-errors", "match-vacuity", "match-broadness", "map-scope", "sugar-universal",
}


def _only_single_atom_failures(log: list[str]) -> bool:
    failed = [line.split(":", 1)[0].strip() for line in log if "FAILED" in line]
    return bool(failed) and all(name in _SINGLE_ATOM_CHECKS for name in failed)


MAX_WRITER_OBJECTIONS = 8

_STEP_ID = re.compile(r"\.step\d+")


def _proposal_key(packet_text: str, schema_text: str, decisions: list[AtomDecision]) -> str:
    """Everything a condition proposal depends on; the packet's step number is only a label."""
    payload = json.dumps({
        "packet": _STEP_ID.sub("", packet_text),
        "schema": schema_text,
        "decisions": [to_dict(d) for d in decisions],
    }, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


class _ConditionPrefetcher:
    """Writes and reviews the next requirements' conditions while the loop works on the current one.

    Stage 2 asks for one requirement at a time, and nearly all its time is
    model calls. A requirement whose scopes no earlier open requirement
    shares gets the same packet now as when the loop reaches it, so its
    proposal (and the review of each atom) can be made ahead, in parallel.
    The loop uses a prefetched proposal only when everything it depends on
    (packet, schema, earlier decisions) is exactly what the loop would send,
    and a prefetched review only for the identical atom under the same
    schema; anything else is asked again. So the run sees the same answers
    to the same questions, sooner.
    """

    def __init__(self, workers: int, propose: Any, review_atom: AtomReviewer, schema_path: Path, workdir: Path):
        from concurrent.futures import ThreadPoolExecutor

        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="autocedar-prefetch")
        self.workers = workers
        self.propose = propose
        self.review_atom = review_atom
        self.schema_path = schema_path
        self.workdir = workdir
        self.jobs: dict[str, tuple[str, Any]] = {}
        self.done: set[str] = set()
        self.stats = {"submitted": 0, "used": 0, "discarded": 0}

    def _job(self, node: Any, packet_text: str, decisions: list[AtomDecision], intent_map: IntentMap,
             approved: list[PropertyAtom], taken: set[str]) -> Any:
        result = self.propose(packet_text, str(self.schema_path), approved, decisions)
        try:
            proposed = _normalize_property_proposals(result)
            if proposed and not getattr(result, "map_objection", None) and callable(
                    getattr(self.review_atom, "prefetch", None)):
                copies = []
                for atom in proposed:
                    c = attach_source_ids(_ground_in_condition(copy.deepcopy(atom), node, set(taken)), [node.id])
                    symbolic_verify_atom(c, str(self.schema_path), prior_atoms=approved)
                    _check_against_map(intent_map, c, node)
                    _check_safety_in_slice(intent_map, c, node, approved, self.schema_path,
                                           self.workdir / f"p{node.ordinal:04d}")
                    copies.append(c)
                self.review_atom.prefetch(copies, minimum=1)
        except Exception:
            pass  # the loop reviews on its own what was not stored
        return result

    def top_up(self, *, frontier: list[Any], open_ids: set[str], active: Any, intent_map: IntentMap,
               packet_for: Callable[[Any], str], schema_text: str, decisions_for: Callable[[Any], list[AtomDecision]],
               approved: list[PropertyAtom], taken: set[str]) -> None:
        busy = sum(1 for _, f in self.jobs.values() if not f.done())
        if busy >= self.workers:
            return
        seen_scopes: set[str] = set()
        for node in frontier:
            if node.id not in open_ids:
                continue
            scopes = {sc.id for sc in intent_map.scopes_for_node(node.id)}
            independent = not (scopes & seen_scopes)
            seen_scopes |= scopes
            if node is active or node.id in self.jobs or node.id in self.done or not independent:
                continue
            decisions = decisions_for(node)
            packet_text = packet_for(node)
            key = _proposal_key(packet_text, schema_text, decisions)
            future = self.pool.submit(self._job, node, packet_text, decisions, intent_map,
                                      list(approved), set(taken))
            self.jobs[node.id] = (key, future)
            self.stats["submitted"] += 1
            busy += 1
            if busy >= self.workers:
                return

    def take(self, node_id: str, key: str) -> Any:
        """The prefetched proposal for this node if it was made from exactly this input, else None."""
        self.done.add(node_id)
        job = self.jobs.pop(node_id, None)
        if job is None:
            return None
        made_for, future = job
        try:
            result = future.result()
        except Exception:
            result = None
        if made_for != key or result is None:
            self.stats["discarded"] += 1
            return None
        self.stats["used"] += 1
        return result

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


def _scope_lines(intent_map: IntentMap, scope_ids: list[str], text: dict[str, str]) -> list[str]:
    lines: list[str] = []
    for sid in dict.fromkeys(scope_ids):
        scope = intent_map.scope_by_id.get(sid)
        if scope is None:
            continue
        lines.append(f"Scope {scope.id}: {scope.principal_type} / {_bare_action_name(scope.action)} / "
                     f"{scope.resource_type} (its slices are ORed; the sentences of one slice are ANDed)")
        for sl in intent_map.scope_slices(sid):
            lines.append(f"  Slice {sl.id}: {sl.summary}")
            lines.extend(f"    - [{n}] {text.get(n, '?')}" for n in intent_map.slice_conditions(sl.id))
        for n in intent_map.restrictions(sid):
            lines.append(f"  Restricts every request: [{n}] {text.get(n, '?')}")
    return lines


def _judge_writer_objection(
    *,
    intent_map: IntentMap,
    objection: dict[str, Any],
    node: Any,
    source_doc: Any,
    schema_text: str,
    review_atom: AtomReviewer,
    index: int,
) -> tuple[bool, AtomDecision, list[str]]:
    """Have the condition writer's objection to the map judged, and apply it when approved.

    Returns (changed, decision, sentences that left the map). The map changes
    only when the reviewer approves and the changed map passes the structure
    checks; otherwise the decision tells the writer why the map stands.
    """
    text = {n.id: n.text for n in source_doc.nodes}
    node_ids = set(text)
    kind = objection.get("kind", "")
    objection = {**objection, "node_id": node.id}
    sentence = intent_map.condition(node.id)
    placement = [
        f"condition of slice {sl.id} of scope {sl.scope_id}"
        for sl in intent_map.slices if sentence is not None and sl.id in sentence.slice_ids
    ] + [f"restricts every request of scope {sid}" for sid in (sentence.restricts_scope_ids if sentence else [])]
    touched = [s.id for s in intent_map.scopes_for_node(node.id)]
    touched += list(objection.get("restricts_scope_ids") or [])
    touched += [intent_map.slice_by_id[i].scope_id for i in objection.get("slice_ids") or [] if i in intent_map.slice_by_id]
    if objection.get("scope_id"):
        touched.append(objection["scope_id"])

    def refused(reason: str) -> tuple[bool, AtomDecision, list[str]]:
        return False, AtomDecision(
            atom_name=f"writer_map_objection:{node.id}",
            action="reject",
            reason=reason,
            edit_delta={"stage": "stage2_writer_map_objection", "source_node_ids": [node.id],
                        "objection": objection},
        ), []

    groups = [[n for n in g if n in node_ids] for g in objection.get("slice_groups") or []]
    groups = [g for g in groups if g]
    if kind == "reslice_scope" and (objection.get("scope_id") not in intent_map.scope_by_id or not groups):
        return refused("The map stands: a reslice needs an existing scope id and its groups of sentences. "
                       "Write the condition for the map as it is.")
    trial = IntentMap.from_dict(intent_map.to_dict())
    left: list[str] = []
    if kind == "reslice_scope":
        left = trial.reslice(objection["scope_id"], groups, prefix=f"sl_writer{index}", summary=objection.get("detail", ""))
    else:
        problem = trial.apply_objection(objection, node_ids)
        if problem:
            return refused(f"The map stands: the objection could not be applied ({problem}). "
                           "Write the condition for the map as it is.")
    errors = trial.structure_errors(source_doc, schema_triples(schema_text, cedar_path=CEDAR_PATH))
    if errors:
        return refused("The map stands: the change would break the map's structure ("
                       + "; ".join(errors[:3]) + "). Write the condition for the map as it is.")
    question = MapObjectionQuestion(
        objection=objection,
        sentence=f"[{node.id}] {node.text}",
        placement=placement,
        affected=_scope_lines(intent_map, touched, text),
        outline=intent_map.outline,
    )
    _, decision = _normalize_review_result(question, review_atom(question))
    decision.atom_name = f"writer_map_objection:{node.id}"
    decision.edit_delta = {**(decision.edit_delta or {}), "stage": "stage2_writer_map_objection",
                           "source_node_ids": [node.id], "objection": objection}
    if decision.action != "approve":
        decision.reason = ("The map review kept the map: " + (decision.reason or "")
                           + " Write the condition for the map as it is.")
        return False, decision, []
    intent_map.scopes, intent_map.slices, intent_map.sentences = trial.scopes, trial.slices, trial.sentences
    return True, decision, left


def _duplicate_decision(atom_name: str, stage: str) -> AtomDecision:
    return AtomDecision(
        atom_name=atom_name,
        action="reject",
        reason=(
            f"Duplicate {stage} atom name already approved earlier; "
            "skipped to preserve one artifact per atom name."
        ),
        edit_delta={"duplicate_skipped": True},
    )


def _align_repaired_property_atom(
    *,
    rejected_atom: PropertyAtom,
    replacement: PropertyAtom,
    reason: str,
) -> PropertyAtom:
    """Return the repairer-selected replacement without hidden intent rewrites."""

    _ = rejected_atom, reason
    return replacement


def _notify_review_stage(review_atom: AtomReviewer, label: str, total: int | None) -> None:
    callback = getattr(review_atom, "begin_stage", None)
    if callable(callback):
        callback(label, total)


def _notify_review_stage_complete(
    review_atom: AtomReviewer,
    label: str,
    decisions: list[AtomDecision],
) -> None:
    callback = getattr(review_atom, "end_stage", None)
    if callable(callback):
        approved = sum(1 for decision in decisions if decision.action == "approve")
        rejected = len(decisions) - approved
        callback(label, approved, rejected)


def _notify_schema_ready(review_atom: AtomReviewer, schema_text: str) -> None:
    callback = getattr(review_atom, "schema_ready", None)
    if callable(callback):
        callback(schema_text)


def _notify_property_progress(review_atom: AtomReviewer, **payload: Any) -> None:
    callback = getattr(review_atom, "property_progress", None)
    if callable(callback):
        callback(payload)


def _notify_property_plan_ready(
    review_atom: AtomReviewer,
    properties: list[PropertyAtom],
) -> None:
    callback = getattr(review_atom, "property_plan_ready", None)
    if callable(callback):
        callback(properties)


def _detect_schema_amendments(prop_atoms: list[PropertyAtom]) -> list[dict[str, Any]]:
    """Stage 1.5: list schema amendments forced by Stage 2 sugar atoms.

    Current behavior records amendments to the corpus; callers can surface
    them to the user as host-application obligations.
    """
    out: list[dict[str, Any]] = []
    for atom in prop_atoms:
        if atom.constraint_type == "rate_limit" and atom.rate_limit_counter_attr:
            out.append(
                {
                    "kind": "context_attribute",
                    "atom": atom.name,
                    "action": atom.action,
                    "attribute": atom.rate_limit_counter_attr,
                    "type": "Long",
                    "rationale": (
                        f"rate_limit atom {atom.name!r} requires the host application "
                        f"to maintain context.{atom.rate_limit_counter_attr}"
                    ),
                },
            )
    return out


def _materialize_scenario_dir(
    session_dir: Path,
    spec_text: str,
    schema_text: str,
    plan_py: str,
    references: dict[str, str],
) -> Path:
    """Stand up a v1-harness-shaped scenario directory under the session."""
    scenario_dir = session_dir / "scenario"
    scenario_dir.mkdir(exist_ok=True)
    (scenario_dir / "policy_spec.md").write_text(spec_text)
    (scenario_dir / "schema.cedarschema").write_text(schema_text)
    (scenario_dir / "verification_plan.py").write_text(plan_py)
    refs_dir = scenario_dir / "references"
    refs_dir.mkdir(exist_ok=True)
    for name, cedar in references.items():
        (refs_dir / f"{name}.cedar").write_text(cedar)
    return scenario_dir


def _example_to_dict(example: Any) -> dict[str, Any]:
    """Best-effort serialization of an Example dataclass for the corpus log."""
    return {
        "description": example.description,
        "request_dict": example.request_dict,
        "decision_under_chosen": example.decision_under_chosen,
        "decisions_under_alternatives": example.decisions_under_alternatives,
        "diagnostic_for": example.diagnostic_for,
    }


def _critic_score_to_dict(score: CriticScore) -> dict[str, Any]:
    out: dict[str, Any] = {d: getattr(score, d) for d in CRITIC_DIMENSIONS}
    out["composite_mean"] = score.composite_mean
    out["composite_min"] = score.composite_min
    out["rationales"] = score.rationales
    return out
