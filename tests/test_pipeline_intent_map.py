"""End-to-end tests of the intent-map path through ``autocedar.pipeline.author``.

The map builder and condition proposer are stubs, so no model runs; Cedar and
CVC5 do run, because the path checks, merges and verifies real Cedar.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from autocedar.atoms import ActionAtom, AttributeAtom, PropertyAtom
from autocedar.corpus import AtomDecision
from autocedar.harness.orchestrator import run_verification
from autocedar.intent_map import IntentMap, MapScope, MapSentence, MapSlice, PermissionsQuestion, SliceQuestion
from autocedar.pipeline import MAX_CONDITION_ATTEMPTS, author
from autocedar.source_doc import compile_source_document
from tests.reviewers import approve_checked
from tests.test_intent_map import CONDITIONS, SCHEMA, SPEC, node_ids, requires_cedar, work_order_map

pytestmark = requires_cedar


def _scopes_in(packet: str) -> list[tuple[str, str]]:
    return re.findall(r"Scope (\S+): principal \S+, action (\S+), resource \S+", packet)


def _focus(packet: str) -> str:
    return re.search(r"source_id: (src\.[A-Za-z0-9_.-]+)", packet).group(1)


class Proposer:
    """Answers each condition packet with one condition atom per scope."""

    def __init__(self, doc, *, skip: set[str] = frozenset(), wrong_first: set[str] = frozenset()):
        self.text = {n.id: n.text for n in doc.nodes}
        self.skip = skip
        self.wrong_first = set(wrong_first)
        self.calls: list[tuple[str, list[AtomDecision]]] = []

    def __call__(self, packet: str, schema_path: str, prior_atoms, decisions) -> list[PropertyAtom]:
        node = _focus(packet)
        self.calls.append((node, list(decisions)))
        if node in self.skip:
            return []
        expr = next(v for k, v in CONDITIONS.items() if k in self.text[node])
        atoms = []
        for scope_id, action in _scopes_in(packet):
            if node in self.wrong_first:
                self.wrong_first.discard(node)
                action = "signoff" if action == "release" else "release"
            atoms.append(PropertyAtom(
                name=f"{action}_{expr.split('.')[-1].split()[0].lower()}",
                rationale="stub",
                plain_english_summary=expr,
                source_excerpt="",
                constraint_type="condition",
                action=action,
                principal_types=["User"],
                resource_types=["WorkOrder"],
                reference_cedar=(
                    f'permit (principal is User, action == Action::"{action}", '
                    f"resource is WorkOrder) when {{ {expr} }};"
                ),
            ))
        return atoms


def _synthesize_exact(scenario_dir: Path) -> Path:
    """Write the plan's own ceilings as the candidate: the exact policy."""
    ceilings = sorted((scenario_dir / "references").glob("ceiling__*.cedar"))
    candidate = scenario_dir / "candidate.cedar"
    candidate.write_text("\n\n".join(p.read_text() for p in ceilings) + "\n")
    return candidate


def _setup(tmp_path: Path):
    spec = tmp_path / "spec.md"
    spec.write_text(SPEC)
    schema = tmp_path / "schema.cedarschema"
    schema.write_text(SCHEMA)
    return spec, schema, compile_source_document(SPEC)


def test_mapped_run_derives_an_exact_plan_from_conditions(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    proposer = Proposer(doc)

    result = author(
        spec, tmp_path / "out", session_id="mapped",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=proposer,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    assert result.candidate_path.is_file()
    session = result.session_dir
    plan = (session / "stage2" / "final_plan" / "verification_plan.py").read_text()
    for name in ("floor__s_release__sl_release", "ceiling__s_release",
                 "floor__s_signoff__sl_signoff", "ceiling__s_signoff",
                 "no_runtime_errors__release__User__WorkOrder"):
        assert f'"name": "{name}"' in plan
    # Each requirement was proposed once, from its own packet, in document order.
    ids = node_ids(doc)
    assert [node for node, _ in proposer.calls] == [
        ids["release:inspector"], ids["release:defect count"],
        ids["signoff:inspector"], ids["signoff:on hold"],
    ]
    assert json.loads((session / "stage2" / "map_status.json").read_text())["root_solved"] is True
    dag = json.loads((session / "stage0" / "intent_dag.json").read_text())
    assert {"and_condition_of", "or_alternative_of", "interprets"} <= {e["type"] for e in dag["edges"]}
    ledger = json.loads((session / "stage0" / "coverage_ledger.json").read_text())
    assert sorted(ledger["authorization_nodes"]) == sorted(
        ids[k] for k in ("release:inspector", "release:defect count", "signoff:inspector", "signoff:on hold")
    )
    # The candidate built from the derived ceilings passes the derived plan.
    assert run_verification(str(result.candidate_path.parent)).loss == 0


def test_requirement_without_an_approved_atom_stops_before_synthesis(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)
    proposer = Proposer(doc, skip={ids["signoff:on hold"]})

    def must_not_synthesize(scenario_dir: Path) -> Path:
        raise AssertionError("synthesis must not start with an unsolved map")

    result = author(
        spec, tmp_path / "out", session_id="unsolved",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=proposer,
        synthesize=must_not_synthesize,
        schema_path_override=str(schema),
    )

    assert result.candidate_path == Path("")
    assert "Stopped before synthesis" in result.notes[0]
    assert ids["signoff:on hold"] in result.notes[0]
    attempts = [node for node, _ in proposer.calls if node == ids["signoff:on hold"]]
    assert len(attempts) == MAX_CONDITION_ATTEMPTS
    status = json.loads((result.session_dir / "stage2" / "map_status.json").read_text())
    assert status["blocking_conditions"] == [ids["signoff:on hold"]]


def test_wrong_action_atom_is_rejected_and_the_retry_sees_why(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)
    first = ids["release:inspector"]
    proposer = Proposer(doc, wrong_first={first})

    result = author(
        spec, tmp_path / "out", session_id="wrong",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=proposer,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    retries = [decisions for node, decisions in proposer.calls if node == first]
    assert len(retries) == 2
    assert any("map-scope: FAILED" in d.reason or "match no scope" in d.reason for d in retries[1])


def test_map_is_revised_after_structure_errors_and_review_rejection(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    calls: list[dict] = []

    def mapper(**kw) -> IntentMap:
        calls.append(kw)
        m = work_order_map(doc)
        if len(calls) == 1:
            m.sentences = [s for s in m.sentences if s.node_id != node_ids(doc)["signoff:on hold"]]
            m.sentences[2] = MapSentence(m.sentences[2].node_id, "condition", ["sl_nowhere"])
        return m

    map_reviews: list[str] = []

    def reviewer(atom):
        if isinstance(atom, IntentMap):
            map_reviews.append(atom.review_text)
            if len(map_reviews) == 1:
                return AtomDecision("intent_map", "reject", reason="Put the hold rule under sign off.")
            return AtomDecision("intent_map", "approve", intent_acknowledged_by_user=True)
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="rounds",
        review_atom=reviewer,
        map_intent=mapper,
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    assert len(calls) == 3
    assert "unknown slice 'sl_nowhere'" in calls[1]["feedback"]
    assert calls[2]["feedback"] == "Put the hold rule under sign off."
    assert calls[2]["previous"] is not None
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert record["approved"] is True
    assert [("structure_errors" in r, r.get("decision", {}).get("action")) for r in record["rounds"]] == [
        (True, None), (False, "reject"), (False, "approve"),
    ]
    assert "INTENT MAP" in map_reviews[0]


def test_unapproved_map_stops_before_any_atom(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    proposer = Proposer(doc)

    result = author(
        spec, tmp_path / "out", session_id="rejected",
        review_atom=lambda atom: AtomDecision("intent_map", "reject", reason="Wrong slices."),
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=proposer,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert "intent map was not approved" in result.notes[0]
    assert proposer.calls == []


@pytest.mark.parametrize("rounds", [1, 5])
def test_map_rounds_cap_the_mapper_calls(tmp_path: Path, rounds: int) -> None:
    spec, schema, doc = _setup(tmp_path)
    calls: list[dict] = []

    result = author(
        spec, tmp_path / "out", session_id=f"rounds-{rounds}",
        review_atom=lambda atom: AtomDecision("intent_map", "reject", reason="Wrong slices."),
        map_intent=lambda **kw: calls.append(kw) or work_order_map(doc),
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        max_map_rounds=rounds,
    )

    assert len(calls) == rounds
    assert f"not approved after {rounds} rounds" in result.notes[0]


@pytest.mark.parametrize("marked", [None, False])
@pytest.mark.parametrize("answer", ["approve", "reject"])
def test_unmarked_scope_is_settled_by_one_yes_or_no_question(
    tmp_path: Path, answer: str, marked: bool | None,
) -> None:
    spec, schema, doc = _setup(tmp_path)
    questions: list[PermissionsQuestion] = []

    def mapper(**kw) -> IntentMap:
        # A map that calls the list "examples" without saying why is treated
        # like one that leaves it unmarked: AutoCedar asks.
        m = work_order_map(doc)
        m.scopes[1].exhaustive = marked
        return m

    def reviewer(atom):
        if isinstance(atom, PermissionsQuestion):
            questions.append(atom)
            return AtomDecision(atom.name, answer, reason="" if answer == "approve" else "Examples only.",
                                intent_acknowledged_by_user=answer == "approve")
        if isinstance(atom, IntentMap):
            assert "does not say whether all ways are listed" in atom.review_text
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id=f"question-{answer}-{marked}",
        review_atom=reviewer,
        map_intent=mapper,
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact if answer == "approve" else _synthesize_floors,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    assert [[s.id for s in q.scopes] for q in questions] == [["s_signoff"]]
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert record["permissions_complete"]["complete"] is (answer == "approve")
    assert record["permissions_complete"]["answered_by"] == "person"
    assert record["map"]["scopes"][1]["exhaustive"] is (answer == "approve")
    plan = (result.session_dir / "stage2" / "final_plan" / "verification_plan.py").read_text()
    # Yes gives the scope a ceiling equal to its floors; no leaves only the floor.
    assert ('"name": "ceiling__s_signoff"' in plan) is (answer == "approve")
    assert '"name": "floor__s_signoff__sl_signoff"' in plan


def _synthesize_floors(scenario_dir: Path) -> Path:
    """Write the plan's floors as the candidate: enough when no ceiling bounds them."""
    floors = sorted((scenario_dir / "references").glob("floor__*.cedar"))
    candidate = scenario_dir / "candidate.cedar"
    candidate.write_text("\n\n".join(p.read_text() for p in floors) + "\n")
    return candidate


def test_named_objection_is_applied_without_asking_the_mapper_again(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)
    calls: list[dict] = []

    def mapper(**kw) -> IntentMap:
        # The classic slip: the sign-off hold rule attached to release.
        calls.append(kw)
        m = work_order_map(doc)
        hold = next(s for s in m.sentences if s.node_id == ids["signoff:on hold"])
        hold.slice_ids = ["sl_release"]
        return m

    reviews: list[str] = []

    def reviewer(atom):
        if isinstance(atom, IntentMap):
            reviews.append(atom.review_text)
            if len(reviews) == 1:
                return AtomDecision("intent_map", "reject", reason="Hold rule is under release.", edit_delta={
                    "review_channel": "model",
                    "map_objections": [{"kind": "move_condition", "node_id": ids["signoff:on hold"],
                                        "slice_ids": ["sl_signoff"], "detail": "It sits in the sign-off section."}],
                })
            return AtomDecision("intent_map", "approve", intent_acknowledged_by_user=True)
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="objection",
        review_atom=reviewer, map_intent=mapper,
        propose_property_atom=Proposer(doc), synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    assert len(calls) == 1
    assert len(reviews) == 2
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert record["rounds"][0]["objections_applied"][0]["kind"] == "move_condition"
    hold = next(s for s in record["map"]["sentences"] if s["node_id"] == ids["signoff:on hold"])
    assert hold["slice_ids"] == ["sl_signoff"]


def test_objection_the_map_cannot_apply_goes_to_the_mapper(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    calls: list[dict] = []

    def mapper(**kw) -> IntentMap:
        calls.append(kw)
        return work_order_map(doc)

    def reviewer(atom):
        if isinstance(atom, IntentMap) and len(calls) == 1:
            return AtomDecision("intent_map", "reject", reason="Split release.", edit_delta={
                "review_channel": "model",
                "map_objections": [{"kind": "other", "detail": "Release needs a second slice for supervisors."}],
            })
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="objection-other",
        review_atom=reviewer, map_intent=mapper,
        propose_property_atom=Proposer(doc), synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    assert len(calls) == 2
    assert calls[1]["feedback"] == "- Release needs a second slice for supervisors."


def test_map_scope_without_a_schema_action_extends_the_schema(tmp_path: Path) -> None:
    from autocedar.atoms import ActionAtom

    spec, schema, doc = _setup(tmp_path)
    schema.write_text(SCHEMA.replace("action release, signoff", "action release"))
    requests: list[str] = []
    mapper_actions: list[str] = []

    def mapper(**kw):
        mapper_actions.append(kw["schema_actions"])
        return work_order_map(doc)

    def propose_schema_atoms(text: str):
        requests.append(text)
        return [ActionAtom(name="signoff", rationale="stub", plain_english_summary="Sign off a work order.",
                           source_excerpt="", principal_types=["User"], resource_types=["WorkOrder"])]

    def run(session_id: str, **kw):
        return author(
            spec, tmp_path / "out", session_id=session_id,
            review_atom=approve_checked,
            map_intent=mapper,
            propose_schema_atoms=propose_schema_atoms,
            propose_property_atom=Proposer(doc),
            synthesize=_synthesize_exact,
            schema_path_override=str(schema),
            **kw,
        )

    result = run("extend")

    assert result.notes == []
    assert "action signoff" in result.schema_text
    assert len(requests) == 1
    assert "action signoff, principal User, resource WorkOrder" in requests[0]
    assert "The schema can still gain actions" in mapper_actions[0]
    assert "the work order is not on hold" in requests[0]  # the sentence that needs it
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert record["rounds"][0] == {
        "round": 1, "schema_extended_for": [["User", "signoff", "WorkOrder"]], "schema_refused": [], "left_out": [],
    }
    assert run_verification(str(result.candidate_path.parent)).loss == 0

    # A spent repair budget leaves the schema as it is, and the map stops on the gap.
    schema.write_text(SCHEMA.replace("action release, signoff", "action release"))
    stopped = run("fixed", max_schema_gap_repairs=0)
    assert len(requests) == 1
    assert "the schema has no action 'signoff'" in stopped.notes[0]
    assert not any("can still gain" in a for a in mapper_actions[1:])


def test_action_the_schema_review_refuses_leaves_the_map(tmp_path: Path) -> None:
    from autocedar.atoms import ActionAtom

    spec, schema, doc = _setup(tmp_path)
    schema.write_text(SCHEMA.replace("action release, signoff", "action release"))
    ids = node_ids(doc)
    map_texts: list[str] = []

    mapper_calls: list[dict] = []

    def reviewer(atom):
        if isinstance(atom, ActionAtom):
            return AtomDecision(atom.name, "reject", reason="Not an access-control requirement.")
        if isinstance(atom, IntentMap):
            map_texts.append(atom.review_text)
            # The map review asks again for a sentence the schema review left out.
            return AtomDecision("intent_map", "reject", reason="Sign off is missing.", edit_delta={
                "map_objections": [{"kind": "other", "detail": "Add sign off.", "node_id": ids["signoff:on hold"]}],
            })
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="refused",
        review_atom=reviewer,
        map_intent=lambda **kw: mapper_calls.append(kw) or work_order_map(doc),
        propose_schema_atoms=lambda text: [ActionAtom(
            name="signoff", rationale="stub", plain_english_summary="Sign off a work order.",
            source_excerpt="", principal_types=["User"], resource_types=["WorkOrder"])],
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    assert "signoff" not in result.schema_text
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert record["rounds"][0]["schema_refused"] == [["User", "signoff", "WorkOrder"]]
    assert sorted(record["rounds"][0]["left_out"]) == sorted([ids["signoff:inspector"], ids["signoff:on hold"]])
    assert "LEFT OUT AFTER SCHEMA REVIEW" in map_texts[0] and "not on hold" in map_texts[0]
    assert [s["id"] for s in record["map"]["scopes"]] == ["s_release"]
    # That refusal stands: the objection is settled, and the mapper is not asked again.
    assert len(mapper_calls) == 1 and len(map_texts) == 1
    assert record["decision"]["action"] == "approve"
    assert record["decision"]["edit_delta"]["settled_by_schema_review"][0]["node_id"] == ids["signoff:on hold"]
    assert run_verification(str(result.candidate_path.parent)).loss == 0


def test_fixed_schema_turns_a_schema_gap_into_a_rewrite_of_the_atom(tmp_path: Path) -> None:
    from dataclasses import replace

    from autocedar.pipeline import PropertyRepairPlan

    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)
    target = ids["release:defect count"]

    class GapProposer(Proposer):
        def __call__(self, packet, schema_path, prior_atoms, decisions):
            atoms = super().__call__(packet, schema_path, prior_atoms, decisions)
            if _focus(packet) == target:
                # A field the fixed schema does not have.
                atoms = [replace(a, reference_cedar=a.reference_cedar.replace("defectCount", "openDefects"))
                         for a in atoms]
            return atoms

    instructions: list[str] = []

    def planner(text, schema_path, atom, decision, prior, schema_text, log):
        return PropertyRepairPlan(action="repair_schema", reason="needs WorkOrder.openDefects",
                                  repair_instruction="Add WorkOrder.openDefects.")

    def repairer(text, schema_path, rejected, reason, prior):
        instructions.append(reason)
        return replace(rejected, name=rejected.name + "_fixed",
                       reference_cedar=rejected.reference_cedar.replace("openDefects", "defectCount"))

    result = author(
        spec, tmp_path / "out", session_id="fixed-schema",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=GapProposer(doc),
        plan_property_repair=planner,
        repair_property_atom=repairer,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        max_schema_gap_repairs=0,
    )

    assert result.notes == []
    assert len(instructions) == 1 and instructions[0].startswith("The schema is fixed")
    assert run_verification(str(result.candidate_path.parent)).loss == 0


def test_schema_repair_the_review_refuses_turns_into_a_rewrite(tmp_path: Path) -> None:
    from dataclasses import replace

    from autocedar.atoms import AttributeAtom
    from autocedar.pipeline import PropertyRepairPlan

    spec, schema, doc = _setup(tmp_path)
    target = node_ids(doc)["release:defect count"]

    class GapProposer(Proposer):
        def __call__(self, packet, schema_path, prior_atoms, decisions):
            atoms = super().__call__(packet, schema_path, prior_atoms, decisions)
            if _focus(packet) == target:
                atoms = [replace(a, reference_cedar=a.reference_cedar.replace("defectCount", "openDefects"))
                         for a in atoms]
            return atoms

    def reviewer(atom):
        if isinstance(atom, AttributeAtom):
            return AtomDecision(atom.name, "reject", reason="defectCount already says this.")
        return approve_checked(atom)

    instructions: list[str] = []

    def repairer(text, schema_path, rejected, reason, prior):
        instructions.append(reason)
        return replace(rejected, name=rejected.name + "_fixed",
                       reference_cedar=rejected.reference_cedar.replace("openDefects", "defectCount"))

    result = author(
        spec, tmp_path / "out", session_id="refused-field",
        review_atom=reviewer,
        map_intent=lambda **kw: work_order_map(doc),
        propose_schema_atoms=lambda text: [AttributeAtom(
            name="openDefects", rationale="stub", plain_english_summary="Open defects.", source_excerpt="",
            on_entity="WorkOrder", field_name="openDefects", cedar_type="Long")],
        propose_property_atom=GapProposer(doc),
        plan_property_repair=lambda *a: PropertyRepairPlan(
            action="repair_schema", reason="needs WorkOrder.openDefects",
            repair_instruction="Add WorkOrder.openDefects."),
        repair_property_atom=repairer,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    assert "openDefects" not in result.schema_text
    assert instructions and instructions[0].startswith(
        "The schema review refused to add what this atom needs: defectCount already says this."
    )
    assert run_verification(str(result.candidate_path.parent)).loss == 0


GUARD_SPEC = """# Work orders

## Permission to release a work order
Action: release
Allow this action if and only if all the following requirements hold:

- Access requires that the work order's defect count [resource.defectCount] is below 1000.
- Access requires that the work order's defect count plus one [resource.defectCount] equals 1.
"""
GUARD_SCHEMA = """entity User;
entity WorkOrder { defectCount: Long };
action release appliesTo { principal: [User], resource: [WorkOrder] };
"""
GUARD_CONDITIONS = {"below 1000": "resource.defectCount < 1000", "plus one": "resource.defectCount + 1 == 1"}


def _guard_run(tmp_path: Path, conditions: dict[str, str], session_id: str):
    from autocedar.intent_map import MapScope, MapSlice

    spec = tmp_path / "spec.md"
    spec.write_text(GUARD_SPEC)
    schema = tmp_path / "schema.cedarschema"
    schema.write_text(GUARD_SCHEMA)
    doc = compile_source_document(GUARD_SPEC)
    nodes = [n for n in doc.nodes if n.text.startswith("- ")]
    intent_map = IntentMap(
        scopes=[MapScope("s_release", "release", "User", "WorkOrder", True)],
        slices=[MapSlice("sl_release", "s_release", "release")],
        sentences=[MapSentence(n.id, "condition", ["sl_release"]) for n in nodes],
    )
    text = {n.id: n.text for n in doc.nodes}

    def proposer(packet, schema_path, prior_atoms, decisions):
        node = _focus(packet)
        expr = next(v for k, v in conditions.items() if k in text[node])
        return [PropertyAtom(
            name=f"release_{len(prior_atoms)}_{len(decisions)}", rationale="stub",
            plain_english_summary=expr, source_excerpt="", constraint_type="condition",
            action="release", principal_types=["User"], resource_types=["WorkOrder"],
            reference_cedar=f'permit (principal is User, action == Action::"release", '
                            f"resource is WorkOrder) when {{ {expr} }};",
        )]

    return author(
        spec, tmp_path / "out", session_id=session_id,
        review_atom=approve_checked, map_intent=lambda **kw: intent_map,
        propose_property_atom=proposer, synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )


def test_atom_that_can_overflow_alone_is_safe_after_the_earlier_range_check(tmp_path: Path) -> None:
    from autocedar.intent_map import GUARDED_BY_SLICE

    result = _guard_run(tmp_path, GUARD_CONDITIONS, "guarded")

    assert result.notes == []
    arithmetic = next(a for a in result.plan.properties if "+ 1" in a.reference_cedar)
    assert GUARDED_BY_SLICE in arithmetic.symbolic_verification_log
    floor = (result.session_dir / "stage2" / "final_plan" / "references").glob("floor__*.cedar")
    text = " ".join(next(floor).read_text().split())
    assert text.index("< 1000") < text.index("+ 1")
    # The calculated plan, used as the candidate, never raises a runtime error.
    assert run_verification(str(result.candidate_path.parent)).loss == 0


def test_atom_that_can_overflow_without_a_guard_is_still_rejected(tmp_path: Path) -> None:
    unguarded = {"below 1000": "resource.defectCount + 1 == 1", "plus one": "resource.defectCount + 1 == 1"}

    result = _guard_run(tmp_path, unguarded, "unguarded")

    assert result.candidate_path == Path("")
    assert "Stopped before synthesis" in result.notes[0]


def test_schema_repair_patches_the_schema_as_it_stands(tmp_path: Path) -> None:
    """The fixer may have declared types the draft never held; recomposing the draft would drop them."""
    from autocedar.atoms import AttributeAtom, EntityAtom, SchemaDraft
    from autocedar.corpus import Session
    from autocedar.pipeline import _repair_schema_gap_and_validate

    schema_text = SCHEMA + "entity Team;\n"  # Team came from the schema fixer, not from an atom
    schema_path = tmp_path / "schema.cedarschema"
    schema_path.write_text(schema_text)
    draft = SchemaDraft(entities={"User": EntityAtom("User", "", "", "")})
    attr = AttributeAtom("WorkOrder__team", "", "", "", on_entity="WorkOrder", field_name="team", cedar_type="Team")

    repaired = _repair_schema_gap_and_validate(
        spec_text="...", schema_text=schema_text, schema_path=schema_path,
        gap={"atom_name": "a", "reason": "needs WorkOrder.team"},
        session=Session("repair", tmp_path / "out"), review_atom=approve_checked,
        propose_schema_atoms=lambda text: [attr], fix_schema=None, draft=draft,
        approved_schema_atoms=[], approved_schema_names=set(), repair_records=[],
    )

    assert repaired is not None
    assert "entity Team;" in repaired and "team: Team" in repaired
    assert schema_path.read_text() == repaired


def test_support_gap_still_missing_after_its_repair_is_not_repaired_again(tmp_path: Path) -> None:
    from dataclasses import replace

    from autocedar.atoms import AttributeAtom, RequiredSchemaSupport
    from autocedar.pipeline import PropertyRepairPlan

    spec, schema, doc = _setup(tmp_path)
    target = node_ids(doc)["release:defect count"]

    class NeedsOpenDefects(Proposer):
        def __call__(self, packet, schema_path, prior_atoms, decisions):
            atoms = super().__call__(packet, schema_path, prior_atoms, decisions)
            if _focus(packet) == target:
                atoms = [replace(a, required_schema_support=[RequiredSchemaSupport(
                    kind="attribute", name="WorkOrder.openDefects", entity="WorkOrder",
                    field_name="openDefects", type_name="Long", reason="open defects")]) for a in atoms]
            return atoms

    repairs: list[str] = []

    def propose_schema_atoms(text: str):
        repairs.append(text)
        # A repair that is approved but adds something else, so the support stays missing.
        return [AttributeAtom("WorkOrder__note", "stub", "", "", on_entity="WorkOrder",
                              field_name="note", cedar_type="String")]

    result = author(
        spec, tmp_path / "out", session_id="repeat-gap",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_schema_atoms=propose_schema_atoms,
        propose_property_atom=NeedsOpenDefects(doc),
        plan_property_repair=lambda *a: PropertyRepairPlan(action="repair_current_property", reason="x"),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert len(repairs) == 1
    assert result.notes == []
    assert run_verification(str(result.candidate_path.parent)).loss == 0


def test_noisy_mode_drops_an_unsolved_requirement_and_synthesizes_the_rest(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)

    result = author(
        spec, tmp_path / "out", session_id="noisy-drop",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Proposer(doc, skip={ids["signoff:on hold"]}),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    assert result.candidate_path.is_file()
    assert "dropped 1 requirement" in result.notes[0]
    session = result.session_dir
    dropped = json.loads((session / "stage2" / "dropped_requirements.json").read_text())
    assert [(d["node_id"], d["effect"]) for d in dropped] == [(ids["signoff:on hold"], "slice removed")]
    assert "not on hold" in dropped[0]["text"]
    plan = (session / "stage2" / "final_plan" / "verification_plan.py").read_text()
    # Sign-off lost its only slice, so it is denied whole rather than allowed
    # without the on-hold condition.
    assert '"name": "ceiling__s_signoff"' in plan
    assert "floor__s_signoff" not in plan
    assert '"name": "floor__s_release__sl_release"' in plan
    assert run_verification(str(result.candidate_path.parent)).loss == 0


def test_a_second_reviewer_settles_a_map_the_first_still_rejects(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    calls: list[dict] = []
    settled: list[str] = []

    def reviewer(atom):
        if isinstance(atom, IntentMap):
            return AtomDecision("intent_map", "reject", reason="Sentence 3 is not a requirement.")
        return approve_checked(atom)

    def second(imap):
        settled.append(imap.review_text)
        return AtomDecision("intent_map", "approve")

    result = author(
        spec, tmp_path / "out", session_id="noisy-map",
        review_atom=reviewer,
        map_intent=lambda **kw: calls.append(kw) or work_order_map(doc),
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        max_map_rounds=2,
        noisy=True,
        settle_map=second,
    )

    assert len(calls) == 2
    assert len(settled) == 1 and "not a requirement" in settled[0]
    assert result.candidate_path.is_file()
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert record["approved"] is True
    assert record["settled_by_second_reviewer"] is True
    assert "not a requirement" in record["open_objections"][0]


def test_open_map_objections_stop_the_run_without_a_second_reviewer(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)

    def reviewer(atom):
        if isinstance(atom, IntentMap):
            return AtomDecision("intent_map", "reject", reason="Sentence 3 is not a requirement.")
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="noisy-open",
        review_atom=reviewer,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        max_map_rounds=1,
        noisy=True,
    )

    assert not result.candidate_path.is_file()
    assert "No second reviewer" in " ".join(result.notes)


def test_objections_the_second_reviewer_upholds_stop_the_run(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)

    def reviewer(atom):
        if isinstance(atom, IntentMap):
            return AtomDecision("intent_map", "reject", reason="Sentence 3 is not a requirement.")
        return approve_checked(atom)

    def second(imap):
        return AtomDecision("intent_map", "reject", reason="Agreed.", edit_delta={
            "map_objections": [{"kind": "other", "detail": "Sentence 3 is not a requirement."}]})

    result = author(
        spec, tmp_path / "out", session_id="noisy-upheld",
        review_atom=reviewer,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        max_map_rounds=1,
        noisy=True,
        settle_map=second,
    )

    assert not result.candidate_path.is_file()
    assert "did not settle" in " ".join(result.notes)


def test_noisy_mode_leaves_out_a_scope_the_fixed_schema_lacks(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)

    def mapper(**kw) -> IntentMap:
        imap = work_order_map(doc)
        imap.scopes.append(MapScope("s_archive", "archive", "User", "WorkOrder", True, "Archive"))
        imap.slices.append(MapSlice("sl_archive", "s_archive", "anyone archives"))
        imap.sentences = [s for s in imap.sentences if s.node_id != ids["rule"]]
        imap.sentences.append(MapSentence(ids["rule"], "condition", ["sl_archive"]))
        return imap

    result = author(
        spec, tmp_path / "out", session_id="noisy-schema",
        review_atom=approve_checked,
        map_intent=mapper,
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    assert result.candidate_path.is_file()
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert record["approved"] is True
    assert record["rounds"][0]["left_out"] == [ids["rule"]]
    assert "s_archive" not in {s["id"] for s in record["map"]["scopes"]}


def test_noisy_mode_adds_a_missing_action_through_schema_repair(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)

    def mapper(**kw) -> IntentMap:
        imap = work_order_map(doc)
        imap.scopes.append(MapScope("s_archive", "archive", "User", "WorkOrder", True, "Archive"))
        imap.slices.append(MapSlice("sl_archive", "s_archive", "anyone archives"))
        imap.sentences = [s for s in imap.sentences if s.node_id != ids["rule"]]
        imap.sentences.append(MapSentence(ids["rule"], "condition", ["sl_archive"]))
        return imap

    def propose_schema_atoms(text: str):
        return [ActionAtom("archive", "stub", "", "", principal_types=["User"], resource_types=["WorkOrder"])]

    result = author(
        spec, tmp_path / "out", session_id="noisy-extend",
        review_atom=approve_checked,
        map_intent=mapper,
        propose_property_atom=Proposer(doc, skip={ids["rule"]}),
        propose_schema_atoms=propose_schema_atoms,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert "s_archive" in {s["id"] for s in record["map"]["scopes"]}
    assert all(not r.get("left_out") for r in record["rounds"])


def test_noisy_mode_completes_the_schema_for_the_mapped_requirements(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    schema.write_text(SCHEMA.replace(", onHold: Bool", ""))
    requests: list[str] = []

    def propose_schema_atoms(text: str):
        requests.append(text)
        return [
            AttributeAtom("WorkOrder__onHold", "stub", "", "", on_entity="WorkOrder",
                          field_name="onHold", cedar_type="Bool"),
            ActionAtom("archive", "stub", "", "", principal_types=["User"], resource_types=["WorkOrder"]),
            AttributeAtom("WorkOrder__site", "stub", "", "", on_entity="WorkOrder",
                          field_name="site", cedar_type="Site"),
        ]

    result = author(
        spec, tmp_path / "out", session_id="noisy-complete",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Proposer(doc),
        propose_schema_atoms=propose_schema_atoms,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    # One request names every mapped requirement; the field it needed is added,
    # a new action and a field of an undeclared type are not.
    assert len(requests) == 1 and "not on hold" in requests[0]
    assert result.notes == []
    assert result.candidate_path.is_file()
    assert "onHold: Bool" in result.schema_text and "site" not in result.schema_text
    record = json.loads((result.session_dir / "stage1_5" / "schema_completion.json").read_text())
    assert record["done"] is True
    batch = record["batches"][0]
    assert batch["added"] == ["WorkOrder__onHold"]
    assert [s["atom"] for s in batch["skipped"]] == ["archive", "WorkOrder__site"]


def test_noisy_mode_keeps_the_last_reviewed_map_when_a_revision_call_fails(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    calls: list[dict] = []

    def mapper(**kw) -> IntentMap:
        calls.append(kw)
        if len(calls) > 1:
            raise RuntimeError("Codex request timed out after 240s")
        return work_order_map(doc)

    def reviewer(atom):
        if isinstance(atom, IntentMap):
            return AtomDecision("intent_map", "reject", reason="Merge the two slices.")
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="noisy-timeout",
        review_atom=reviewer,
        map_intent=mapper,
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
        settle_map=lambda imap: AtomDecision("intent_map", "approve"),
    )

    assert len(calls) == 2
    assert result.candidate_path.is_file()
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert record["settled_by_second_reviewer"] is True
    assert "Merge the two slices" in record["open_objections"][0]


def test_noisy_mode_removes_a_sentence_both_models_read_as_no_condition(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)
    noise = ids["signoff:on hold"]
    base = Proposer(doc)

    def proposer(packet, schema_path, prior_atoms, decisions):
        atoms = base(packet, schema_path, prior_atoms, decisions)
        if _focus(packet) == noise:
            for atom in atoms:
                atom.reference_cedar = atom.reference_cedar.replace("!resource.onHold", "true")
        return atoms

    def reviewer(atom):
        if isinstance(atom, PropertyAtom) and noise in atom.source_excerpt and "true" in atom.reference_cedar:
            return AtomDecision(atom.name, "reject", reason="Model review: not an access-control requirement.")
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="noisy-noise",
        review_atom=reviewer,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=proposer,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    assert result.candidate_path.is_file()
    dropped = json.loads((result.session_dir / "stage2" / "dropped_requirements.json").read_text())
    assert [(d["node_id"], d["effect"]) for d in dropped] == [(noise, "not a requirement; left the map")]
    plan = (result.session_dir / "stage2" / "final_plan" / "verification_plan.py").read_text()
    # Sign-off keeps its slice with the inspector condition alone.
    assert '"name": "floor__s_signoff__sl_signoff"' in plan


def test_noisy_mode_adds_a_field_an_atom_needed_after_the_schema_completion(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    schema.write_text(SCHEMA.replace(", onHold: Bool", ""))
    requests: list[str] = []

    def propose_schema_atoms(text: str):
        requests.append(text)
        if len(requests) == 1:
            return []
        return [AttributeAtom("WorkOrder__onHold", "stub", "", "", on_entity="WorkOrder",
                              field_name="onHold", cedar_type="Bool")]

    result = author(
        spec, tmp_path / "out", session_id="noisy-late",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Proposer(doc),
        propose_schema_atoms=propose_schema_atoms,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    assert len(requests) == 2 and "onHold" in requests[1]
    assert result.notes == []
    assert result.candidate_path.is_file()
    assert "onHold: Bool" in result.schema_text
    late = json.loads((result.session_dir / "stage1_5" / "schema_completion_late.json").read_text())
    assert late["batches"][0]["added"] == ["WorkOrder__onHold"]


def test_noisy_resume_keeps_a_map_the_second_reviewer_settled(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    calls: list[dict] = []

    def reviewer(atom):
        if isinstance(atom, IntentMap):
            return AtomDecision("intent_map", "reject", reason="Not a requirement.")
        return approve_checked(atom)

    common = dict(
        review_atom=reviewer,
        map_intent=lambda **kw: calls.append(kw) or work_order_map(doc),
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        max_map_rounds=1,
        noisy=True,
        settle_map=lambda imap: AtomDecision("intent_map", "approve"),
    )
    first = author(spec, tmp_path / "out", session_id="first", **common)
    resumed = author(spec, tmp_path / "out", session_id="again", resume_from=first.session_dir, **common)

    assert len(calls) == 1
    assert resumed.candidate_path.is_file()


def test_resumed_map_with_an_unmarked_scope_asks_the_permissions_question(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    questions: list[PermissionsQuestion] = []

    def reviewer(atom):
        if isinstance(atom, PermissionsQuestion):
            questions.append(atom)
            return AtomDecision(atom.name, "approve", intent_acknowledged_by_user=True)
        return approve_checked(atom)

    common = dict(
        review_atom=reviewer,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )
    first = author(spec, tmp_path / "out", session_id="first", **common)
    # Clear one scope's answer, as when the question is to be asked again.
    record_path = first.session_dir / "stage0" / "intent_map.json"
    record = json.loads(record_path.read_text())
    record["map"]["scopes"][1]["exhaustive"] = None
    record_path.write_text(json.dumps(record))

    resumed = author(spec, tmp_path / "out", session_id="again", resume_from=first.session_dir, **common)

    assert [[s.id for s in q.scopes] for q in questions] == [["s_signoff"]]
    again = json.loads((resumed.session_dir / "stage0" / "intent_map.json").read_text())
    assert again["permissions_complete"]["complete"] is True
    assert again["map"]["scopes"][1]["exhaustive"] is True
    assert resumed.candidate_path.is_file()


@pytest.mark.parametrize("answer", ["reject", "approve"])
def test_noisy_mode_asks_whether_an_unconditional_slice_is_a_real_permission(tmp_path: Path, answer: str) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)
    base = Proposer(doc)
    questions: list[SliceQuestion] = []

    def mapper(**kw) -> IntentMap:
        imap = work_order_map(doc)
        imap.slices.append(MapSlice("sl_links", "s_release", "release through a link"))
        imap.sentences = [s for s in imap.sentences if s.node_id != ids["rule"]]
        imap.sentences.append(MapSentence(ids["rule"], "condition", ["sl_links"]))
        return imap

    def proposer(packet, schema_path, prior_atoms, decisions):
        if _focus(packet) != ids["rule"]:
            return base(packet, schema_path, prior_atoms, decisions)
        return [PropertyAtom(
            name="release_through_link", rationale="stub", plain_english_summary="no condition",
            source_excerpt="", constraint_type="condition", action="release",
            principal_types=["User"], resource_types=["WorkOrder"],
            reference_cedar='permit (principal is User, action == Action::"release", resource is WorkOrder) when { true };',
        )]

    def reviewer(atom):
        if isinstance(atom, SliceQuestion):
            questions.append(atom)
            return AtomDecision(atom.name, answer, reason="stub")
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id=f"noisy-unconditional-{answer}",
        review_atom=reviewer,
        map_intent=mapper,
        propose_property_atom=proposer,
        synthesize=_synthesize_exact if answer == "reject" else _synthesize_floors,
        schema_path_override=str(schema),
        noisy=True,
    )

    # One question, naming the scope, the slice's sentence and the other slice.
    assert len(questions) == 1 and questions[0].scope.id == "s_release"
    assert "unless clause" in questions[0].sentences[0]
    assert "defect count" in questions[0].other_slices[0]
    assert result.candidate_path.is_file()
    plan = (result.session_dir / "stage2" / "final_plan" / "verification_plan.py").read_text()
    assert ("sl_links" in plan) is (answer == "approve")
    answers = json.loads((result.session_dir / "stage2" / "unconditional_slices.json").read_text())
    assert answers[0]["keep"] is (answer == "approve")


def test_noisy_mode_tells_the_writer_when_a_missing_field_will_not_be_added(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    schema.write_text(SCHEMA.replace(", onHold: Bool", ""))
    proposer = Proposer(doc)

    result = author(
        spec, tmp_path / "out", session_id="noisy-no-field",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=proposer,
        propose_schema_atoms=lambda text: [],
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    on_hold = node_ids(doc)["signoff:on hold"]
    retries = [decisions for node, decisions in proposer.calls if node == on_hold][1:]
    assert retries and any("will not gain the field" in d.reason for d in retries[0])
    assert result.candidate_path.is_file()


def test_noisy_resume_does_not_run_the_schema_completion_again(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    requests: list[str] = []
    common = dict(
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Proposer(doc),
        propose_schema_atoms=lambda text: requests.append(text) or [],
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )
    first = author(spec, tmp_path / "out", session_id="first", **common)
    # A field added after the completion (as the late completion does) stays.
    record_path = first.session_dir / "stage1_5" / "schema_completion.json"
    record = json.loads(record_path.read_text())
    record["schema_text"] = "stale copy"
    record_path.write_text(json.dumps(record))
    again = author(spec, tmp_path / "out", session_id="again", resume_from=first.session_dir, **common)

    assert len(requests) == 1
    assert "stale copy" not in again.schema_text
    assert again.candidate_path.is_file()


def test_noisy_mode_asks_the_permissions_question_for_each_scope(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    questions: list[PermissionsQuestion] = []

    def mapper(**kw) -> IntentMap:
        m = work_order_map(doc)
        for scope in m.scopes:
            scope.exhaustive = None
        return m

    def reviewer(atom):
        if isinstance(atom, PermissionsQuestion):
            questions.append(atom)
            yes = atom.scopes[0].id == "s_release"
            return AtomDecision(atom.name, "approve" if yes else "reject", reason="" if yes else "Examples.")
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="noisy-per-scope",
        review_atom=reviewer,
        map_intent=mapper,
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    assert [[s.id for s in q.scopes] for q in questions] == [["s_release"], ["s_signoff"]]
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    assert [a["complete"] for a in record["permissions_complete"]["per_scope"]] == [True, False]
    plan = (result.session_dir / "stage2" / "final_plan" / "verification_plan.py").read_text()
    assert '"name": "ceiling__s_release"' in plan
    assert '"name": "ceiling__s_signoff"' not in plan
