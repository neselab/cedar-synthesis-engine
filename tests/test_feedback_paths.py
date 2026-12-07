"""Paths back to earlier steps, and fewer model calls for the same checks.

- The condition writer can object to where the map puts a sentence; a
  reviewer judges the objection, and an approved one changes the map.
- Conditions of one slice that contradict each other go back to the writer
  as named findings, through the feedback rounds.
- A model reviewer judges several atoms, or several scopes, in one call.
- A Cedar failure of one atom under a fixed schema needs no planner call.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from autocedar.atoms import PropertyAtom
from autocedar.corpus import AtomDecision
from autocedar.feedback import run_feedback_rounds, slice_problem_findings
from autocedar.harness.orchestrator import run_verification
from autocedar.intent_map import MapObjectionQuestion, PermissionsQuestion
from autocedar.llm import ConditionProposal
from autocedar.model_review import ModelReviewer
from autocedar.pipeline import author
from autocedar.policy_audit import AuditFinding, PolicyAuditResponse
from tests.reviewers import approve_checked
from tests.test_intent_map import node_ids, requires_cedar, work_order_map
from tests.test_pipeline_intent_map import Proposer, _focus, _setup, _synthesize_exact

pytestmark = requires_cedar


def _misplaced_map(doc):
    """The on-hold sentence wrongly placed in the release slice."""
    imap = work_order_map(doc)
    on_hold = node_ids(doc)["signoff:on hold"]
    for s in imap.sentences:
        if s.node_id == on_hold:
            s.slice_ids = ["sl_release"]
    return imap


class ObjectingProposer(Proposer):
    """Objects once to the misplaced sentence, then writes what the packet asks."""

    def __init__(self, doc):
        super().__init__(doc)
        self.target = node_ids(doc)["signoff:on hold"]
        self.objected = False

    def __call__(self, packet, schema_path, prior_atoms, decisions):
        atoms = super().__call__(packet, schema_path, prior_atoms, decisions)
        if _focus(packet) == self.target and not self.objected:
            self.objected = True
            out = ConditionProposal()
            out.map_objection = {"kind": "move_condition", "slice_ids": ["sl_signoff"],
                                 "detail": "The sentence is under 'Permission to sign off'."}
            return out
        return atoms


def test_an_approved_writer_objection_moves_the_sentence(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    proposer = ObjectingProposer(doc)
    questions: list[MapObjectionQuestion] = []

    def reviewer(atom):
        if isinstance(atom, MapObjectionQuestion):
            questions.append(atom)
            return AtomDecision("writer_map_objection", "approve")
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="objection",
        review_atom=reviewer,
        map_intent=lambda **kw: _misplaced_map(doc),
        propose_property_atom=proposer,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    assert result.notes == []
    assert len(questions) == 1 and "sign off" in questions[0].render()
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    moved = next(s for s in record["map"]["sentences"] if s["node_id"] == proposer.target)
    assert moved["slice_ids"] == ["sl_signoff"]
    assert record["writer_objections"][0]["objection"]["kind"] == "move_condition"
    floor = result.session_dir / "stage2" / "final_plan" / "references" / "floor__s_signoff__sl_signoff.cedar"
    assert "onHold" in floor.read_text()
    release = result.session_dir / "stage2" / "final_plan" / "references" / "floor__s_release__sl_release.cedar"
    assert "onHold" not in release.read_text()
    assert run_verification(str(result.candidate_path.parent)).loss == 0


def test_a_rejected_writer_objection_keeps_the_map_and_tells_the_writer(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    proposer = ObjectingProposer(doc)

    def reviewer(atom):
        if isinstance(atom, MapObjectionQuestion):
            return AtomDecision("writer_map_objection", "reject", reason="The release section governs it.")
        return approve_checked(atom)

    result = author(
        spec, tmp_path / "out", session_id="kept",
        review_atom=reviewer,
        map_intent=lambda **kw: _misplaced_map(doc),
        propose_property_atom=proposer,
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )

    retries = [d for node, d in proposer.calls if node == proposer.target]
    assert len(retries) == 2
    assert any("kept the map" in x.reason for x in retries[1])
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    kept = next(s for s in record["map"]["sentences"] if s["node_id"] == proposer.target)
    assert kept["slice_ids"] == ["sl_release"]


def test_contradicting_conditions_go_back_to_the_writer(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    ids = node_ids(doc)
    target = ids["release:defect count"]

    class Contradicting(Proposer):
        def __init__(self, doc, wrong: bool):
            super().__init__(doc)
            self.wrong = wrong

        def __call__(self, packet, schema_path, prior_atoms, decisions):
            atoms = super().__call__(packet, schema_path, prior_atoms, decisions)
            if self.wrong and _focus(packet) == target:
                # Satisfiable alone, but not with the inspector condition of the same slice.
                atoms = [replace(a, reference_cedar=a.reference_cedar.replace(
                    "resource.defectCount == 0", "principal != resource.inspector")) for a in atoms]
            return atoms

    def stop(scenario_dir: Path) -> Path:
        raise AssertionError("no synthesis with a dead slice")

    first = author(
        spec, tmp_path / "out", session_id="dead",
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Contradicting(doc, wrong=True),
        synthesize=stop,
        schema_path_override=str(schema),
    )
    assert "contradict" in first.notes[0]
    findings = slice_problem_findings(first.session_dir)
    assert findings is not None
    (finding,) = findings.findings
    # The fewest conditions that still contradict: both of the release slice.
    assert finding.kind == "wrong_condition" and len(finding.atom_names) == 2

    def resume(patched: Path, out: Path):
        return author(
            spec, out, session_id="dead",
            review_atom=approve_checked,
            map_intent=lambda **kw: work_order_map(doc),
            propose_property_atom=Contradicting(doc, wrong=False),
            synthesize=_synthesize_exact,
            schema_path_override=str(schema),
            resume_from=patched,
        )

    final, history = run_feedback_rounds(
        first.session_dir, rounds=2, out_dir=tmp_path / "feedback", resume=resume, audit_llm=None,
        log=lambda line: None,
    )
    assert history[0]["source"] == "slice check" and history[0]["policy"] is True
    assert run_verification(str(final / "scenario")).loss == 0


def test_feedback_rounds_stop_when_the_audit_approves(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    common = dict(
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )
    first = author(spec, tmp_path / "out", session_id="audited", **common)
    approved = json.loads((first.session_dir / "stage2" / "approved_atoms.json").read_text())
    victim = approved[0]["name"]
    answers = [
        PolicyAuditResponse(decision="reject", reason="one wrong condition", findings=[
            AuditFinding(kind="wrong_condition", atom_names=[victim], detail="Encode it again.")]),
        PolicyAuditResponse(decision="approve", reason="agrees with the document"),
    ]
    llm = SimpleNamespace(_call_parse=lambda **kw: SimpleNamespace(parsed_output=answers.pop(0)))

    final, history = run_feedback_rounds(
        first.session_dir, rounds=3, out_dir=tmp_path / "feedback",
        resume=lambda patched, out: author(spec, out, session_id="audited", resume_from=patched, **common),
        audit_llm=lambda: llm, log=lambda line: None,
    )

    assert [h.get("decision") for h in history] == ["reject", "approve"]
    assert history[0]["revoked"] == [victim]
    assert json.loads((tmp_path / "feedback" / "feedback.json").read_text())["final_session"] == str(final)


def test_model_reviewer_reviews_a_bundle_in_one_call() -> None:
    calls: list[str] = []

    def atom(name: str) -> PropertyAtom:
        return PropertyAtom(name=name, rationale="", plain_english_summary="", source_excerpt="",
                            constraint_type="condition", action="release", principal_types=["User"],
                            resource_types=["WorkOrder"], reference_cedar="permit(principal,action,resource);",
                            symbolic_verified=True)

    llm = SimpleNamespace(
        review_atoms_batch=lambda **kw: calls.append("batch") or {
            a.name: SimpleNamespace(decision="approve", reason="ok") for a in kw["atoms"]},
        review_atom_against_requirements=lambda **kw: calls.append("one") or SimpleNamespace(
            decision="approve", reason="ok"),
    )
    reviewer = ModelReviewer(llm, "spec")
    a, b = atom("a"), atom("b")
    assert reviewer.prefetch([a, b]) == 2
    assert reviewer(a).action == "approve" and reviewer(b).action == "approve"
    # A changed atom is not the one reviewed: it is reviewed on its own.
    c = replace(a, reference_cedar="permit(principal,action,resource) when { false };")
    reviewer(c)
    assert calls == ["batch", "one"]


def test_permissions_question_for_every_scope_in_one_call(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    batches: list[list[str]] = []

    def mapper(**kw):
        imap = work_order_map(doc)
        for scope in imap.scopes:
            scope.exhaustive = None
        return imap

    def batch(question: PermissionsQuestion):
        batches.append([s.id for s in question.scopes])
        return {s.id: AtomDecision(f"permissions_complete:{s.id}", "approve" if s.id == "s_release" else "reject",
                                   edit_delta={"review_channel": "model"}) for s in question.scopes}

    def reviewer(atom):
        assert not isinstance(atom, PermissionsQuestion), "asked one scope at a time"
        return approve_checked(atom)

    reviewer.answer_permissions_batch = batch  # type: ignore[attr-defined]
    result = author(
        spec, tmp_path / "out", session_id="permissions",
        review_atom=reviewer,
        map_intent=mapper,
        propose_property_atom=Proposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )

    assert batches == [["s_release", "s_signoff"]]
    record = json.loads((result.session_dir / "stage0" / "intent_map.json").read_text())
    exhaustive = {s["id"]: s["exhaustive"] for s in record["map"]["scopes"]}
    assert exhaustive == {"s_release": True, "s_signoff": False}


def test_a_cedar_failure_under_a_fixed_schema_needs_no_planner(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    target = node_ids(doc)["release:defect count"]

    class GapProposer(Proposer):
        def __call__(self, packet, schema_path, prior_atoms, decisions):
            atoms = super().__call__(packet, schema_path, prior_atoms, decisions)
            if _focus(packet) == target:
                atoms = [replace(a, reference_cedar=a.reference_cedar.replace("defectCount", "openDefects"))
                         for a in atoms]
            return atoms

    def planner(*args):
        raise AssertionError("the planner has nothing to decide here")

    instructions: list[str] = []

    def repairer(text, schema_path, rejected, reason, prior):
        instructions.append(reason)
        return replace(rejected, name=rejected.name + "_fixed",
                       reference_cedar=rejected.reference_cedar.replace("openDefects", "defectCount"))

    result = author(
        spec, tmp_path / "out", session_id="no-planner",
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
    assert len(instructions) == 1 and "type-correct: FAILED" in instructions[0]


def test_parallel_prefetch_gives_the_same_plan(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    runs = {}
    for parallel in (1, 2):
        proposer = Proposer(doc)
        result = author(
            spec, tmp_path / f"out{parallel}", session_id="prefetch",
            review_atom=approve_checked,
            map_intent=lambda **kw: work_order_map(doc),
            propose_property_atom=proposer,
            synthesize=_synthesize_exact,
            schema_path_override=str(schema),
            parallel=parallel,
        )
        assert result.notes == []
        refs = result.session_dir / "stage2" / "final_plan" / "references"
        runs[parallel] = ({f.name: f.read_text() for f in refs.glob("*.cedar")}, len(proposer.calls))
    assert runs[1][0] == runs[2][0]
    # Sign-off's first requirement shares no scope with release's, so it is written ahead and used.
    stats = json.loads((tmp_path / "out2" / "prefetch" / "stage2" / "prefetch.json").read_text())
    assert stats["used"] >= 1 and stats["discarded"] == 0
    assert runs[2][1] == runs[1][1]


def test_writer_objections_go_to_the_separate_judge(tmp_path: Path) -> None:
    spec, schema, doc = _setup(tmp_path)
    judged: list[MapObjectionQuestion] = []

    def reviewer(atom):
        assert not isinstance(atom, MapObjectionQuestion), "the writer's own reviewer judged the objection"
        return approve_checked(atom)

    def judge(question):
        judged.append(question)
        return AtomDecision("writer_map_objection", "approve")

    result = author(
        spec, tmp_path / "out", session_id="judge",
        review_atom=reviewer,
        map_intent=lambda **kw: _misplaced_map(doc),
        propose_property_atom=ObjectingProposer(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        judge_map_objection=judge,
    )

    assert result.notes == [] and len(judged) == 1


def test_a_sentence_the_audit_named_cannot_be_dropped(tmp_path: Path) -> None:
    from autocedar.policy_audit import apply_audit

    spec, schema, doc = _setup(tmp_path)
    target = node_ids(doc)["signoff:on hold"]
    common = dict(
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
    )
    first = author(spec, tmp_path / "out", session_id="audited", propose_property_atom=Proposer(doc), **common)
    audit = PolicyAuditResponse(decision="reject", reason="missing", findings=[AuditFinding(
        kind="missing_requirement", node_id=target, slice_ids=["sl_signoff"], detail="Not enforced.")])
    apply_audit(first.session_dir, audit, tmp_path / "patched")

    class Dropper(Proposer):
        def __call__(self, packet, schema_path, prior_atoms, decisions):
            atoms = super().__call__(packet, schema_path, prior_atoms, decisions)
            if _focus(packet) == target and not any("policy audit found" in d.reason for d in decisions):
                out = ConditionProposal()
                out.map_objection = {"kind": "drop_sentence", "detail": "Only a notification."}
                return out
            return atoms

    def judge(question):
        raise AssertionError("an audited sentence must not reach the judge")

    resumed = author(spec, tmp_path / "out", session_id="again", resume_from=tmp_path / "patched",
                     propose_property_atom=Dropper(doc), judge_map_objection=judge, **common)

    assert resumed.notes == []
    decisions = json.loads((resumed.session_dir / "stage2" / "decisions.json").read_text())
    assert any(d["atom_name"] == f"writer_map_objection:{target}" and "policy audit found" in d["reason"]
               for d in decisions)
