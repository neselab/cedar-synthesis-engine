"""The whole-policy audit feeds its findings back through ``autocedar resume``."""

from __future__ import annotations

import json
from pathlib import Path

from autocedar.pipeline import author
from autocedar.policy_audit import AuditFinding, PolicyAuditResponse, apply_audit, audit_turn, session_parts
from autocedar.source_doc import source_ids_from_text
from tests.reviewers import approve_checked
from tests.test_intent_map import node_ids, requires_cedar, work_order_map
from tests.test_pipeline_intent_map import Proposer, _setup, _synthesize_exact

pytestmark = requires_cedar


def _first_run(tmp_path: Path):
    spec, schema, doc = _setup(tmp_path)
    common = dict(
        review_atom=approve_checked,
        map_intent=lambda **kw: work_order_map(doc),
        synthesize=_synthesize_exact,
        schema_path_override=str(schema),
        noisy=True,
    )
    first = author(spec, tmp_path / "out", session_id="first", propose_property_atom=Proposer(doc), **common)
    return spec, doc, common, first


def test_audit_turn_lists_the_policy_and_the_approved_conditions(tmp_path: Path) -> None:
    _, _, _, first = _first_run(tmp_path)
    parts = session_parts(first.session_dir)
    turn = audit_turn(parts)
    assert "Final policy:" in turn and parts["policy"].strip()[:40] in turn
    assert all(a["name"] in turn for a in parts["approved"] if a.get("constraint_type") == "condition")


def test_a_wrong_condition_is_written_again_on_resume(tmp_path: Path) -> None:
    spec, doc, common, first = _first_run(tmp_path)
    parts = session_parts(first.session_dir)
    target = next(a for a in parts["approved"] if a.get("constraint_type") == "condition")
    node = source_ids_from_text(target["source_excerpt"])[0]
    audit = PolicyAuditResponse(decision="reject", reason="one condition misreads its sentence", findings=[
        AuditFinding(kind="wrong_condition", atom_names=[target["name"]], detail="it allows too much"),
        AuditFinding(kind="other", detail="a new scope is needed"),
    ])
    patched = tmp_path / "patched"
    report = apply_audit(first.session_dir, audit, patched)

    assert report["revoked_atoms"] == [target["name"]]
    assert node in report["reopened_source_ids"]
    assert [f["kind"] for f in report["not_applied"]] == ["other"]
    ckpt = json.loads((patched / "stage2" / "checkpoint.json").read_text())
    assert target["name"] not in {a["name"] for a in ckpt["approved_atoms"]}
    assert node not in ckpt["completed_source_ids"]
    # The original session is left as it was.
    original = json.loads((first.session_dir / "stage2" / "checkpoint.json").read_text())
    assert target["name"] in {a["name"] for a in original["approved_atoms"]}

    proposer = Proposer(doc)
    resumed = author(spec, tmp_path / "out", session_id="again", resume_from=patched,
                     propose_property_atom=proposer, **common)
    asked = [(n, d) for n, d in proposer.calls if n == node]
    assert asked, "the reopened sentence goes back to the condition writer"
    assert any("Policy audit" in (x.reason or "") for x in asked[0][1])
    assert resumed.candidate_path.is_file()


def test_a_missing_requirement_joins_the_map(tmp_path: Path) -> None:
    spec, doc, common, first = _first_run(tmp_path)
    record = json.loads((first.session_dir / "stage0" / "intent_map.json").read_text())
    ids = node_ids(doc)
    imap = record["map"]
    sentence = next(s for s in imap["sentences"] if s["slice_ids"])
    # Take a mapped sentence out of the map, then let the audit put it back.
    imap["sentences"] = [s for s in imap["sentences"] if s["node_id"] != sentence["node_id"]]
    (first.session_dir / "stage0" / "intent_map.json").write_text(json.dumps(record))
    audit = PolicyAuditResponse(decision="reject", reason="a requirement is missing", findings=[
        AuditFinding(kind="missing_requirement", node_id=sentence["node_id"], slice_ids=sentence["slice_ids"],
                     detail="not enforced"),
    ])
    report = apply_audit(first.session_dir, audit, tmp_path / "patched")
    assert sentence["node_id"] in report["reopened_source_ids"]
    patched_map = json.loads((tmp_path / "patched" / "stage0" / "intent_map.json").read_text())["map"]
    assert sentence["node_id"] in {s["node_id"] for s in patched_map["sentences"]}
    assert ids  # the fixture names its nodes


def test_a_missing_requirement_on_a_mapped_sentence_keeps_its_scopes(tmp_path: Path) -> None:
    spec, doc, common, first = _first_run(tmp_path)
    record = json.loads((first.session_dir / "stage0" / "intent_map.json").read_text())
    sentence = next(s for s in record["map"]["sentences"] if s["slice_ids"])
    other = next(sc["id"] for sc in record["map"]["scopes"]
                 if sc["id"] not in {x["scope_id"] for x in record["map"]["slices"] if x["id"] in sentence["slice_ids"]})
    audit = PolicyAuditResponse(decision="reject", reason="also applies elsewhere", findings=[
        AuditFinding(kind="missing_requirement", node_id=sentence["node_id"], restricts_scope_ids=[other],
                     detail="not enforced on the other scope"),
    ])
    apply_audit(first.session_dir, audit, tmp_path / "patched")
    patched = json.loads((tmp_path / "patched" / "stage0" / "intent_map.json").read_text())["map"]
    after = next(s for s in patched["sentences"] if s["node_id"] == sentence["node_id"])
    assert set(sentence["slice_ids"]) <= set(after["slice_ids"])
    assert other in after["restricts_scope_ids"]


def test_a_has_test_on_an_undeclared_attribute_counts_as_a_missing_field() -> None:
    from autocedar.atoms import PropertyAtom
    from autocedar.pipeline import _undeclared_field_error

    atom = PropertyAtom(
        name="x", rationale="", plain_english_summary="", source_excerpt="", constraint_type="condition",
        action="read", principal_types=["Clerk"], resource_types=["Doc"],
        reference_cedar='permit (principal is Clerk, action == Action::"read", resource is Doc) '
                        "when { context.session has clerk && context.session.clerk == principal };",
        symbolic_verification_log=["satisfiable: FAILED (encoding is vacuous (always denies))"],
    )
    def schema(session_fields: str) -> str:
        return ("entity Clerk;\nentity Doc { clerk?: Clerk };\n"
                f"entity Session {{ {session_fields} }};\n"
                "action read appliesTo { principal: [Clerk], resource: [Doc], context: { session: Session } };\n")

    # Doc declares `clerk`, Session does not: the check is per entity type.
    assert "context.session.clerk" in _undeclared_field_error(atom, schema("active: Bool"))
    assert _undeclared_field_error(atom, schema("active: Bool, clerk?: Clerk")) == ""


def test_a_missing_scope_joins_the_map_with_its_sentences(tmp_path: Path) -> None:
    spec, doc, common, first = _first_run(tmp_path)
    record = json.loads((first.session_dir / "stage0" / "intent_map.json").read_text())
    node = next(s["node_id"] for s in record["map"]["sentences"] if s["slice_ids"])
    audit = PolicyAuditResponse(decision="reject", reason="a scope is missing", findings=[
        AuditFinding(kind="missing_scope", principal_type="User", action="archive", resource_type="WorkOrder",
                     node_ids=[node], detail="users may archive work orders"),
    ])
    report = apply_audit(first.session_dir, audit, tmp_path / "patched")
    assert node in report["reopened_source_ids"]
    patched = json.loads((tmp_path / "patched" / "stage0" / "intent_map.json").read_text())["map"]
    scope = next(s for s in patched["scopes"] if s["action"] == "archive")
    assert scope["exhaustive"] is None
    sl = next(x for x in patched["slices"] if x["scope_id"] == scope["id"])
    assert sl["id"] in next(s for s in patched["sentences"] if s["node_id"] == node)["slice_ids"]


def test_the_next_audit_sees_earlier_findings(tmp_path: Path) -> None:
    spec, doc, common, first = _first_run(tmp_path)
    parts = session_parts(first.session_dir)
    target = next(a for a in parts["approved"] if a.get("constraint_type") == "condition")
    audit = PolicyAuditResponse(decision="reject", reason="r", findings=[
        AuditFinding(kind="wrong_condition", atom_names=[target["name"]], detail="the caller-supplied field proves nothing"),
    ])
    apply_audit(first.session_dir, audit, tmp_path / "patched")
    turn = audit_turn(session_parts(tmp_path / "patched"))
    assert "Findings of earlier audit rounds" in turn and "caller-supplied field proves nothing" in turn


def test_the_auditor_defaults_to_another_family() -> None:
    from autocedar.policy_audit import model_family, other_family_provider

    assert model_family("claude-cli", "claude-sonnet-5-5") == "claude"
    assert model_family("codex", "gpt-6.1-sol") == "gpt"
    assert other_family_provider({"claude"}) == "codex"
    assert other_family_provider({"gpt"}) == "claude-cli"
    assert other_family_provider({"claude", "gpt"}) is None


def test_a_missing_requirement_revokes_the_conditions_it_replaces(tmp_path: Path) -> None:
    spec, doc, common, first = _first_run(tmp_path)
    parts = session_parts(first.session_dir)
    target = next(a for a in parts["approved"] if a.get("constraint_type") == "condition")
    node = source_ids_from_text(target["source_excerpt"])[0]
    record = json.loads((first.session_dir / "stage0" / "intent_map.json").read_text())
    sentence = next(s for s in record["map"]["sentences"] if s["node_id"] == node)
    audit = PolicyAuditResponse(decision="reject", reason="weak", findings=[
        AuditFinding(kind="missing_requirement", node_id=node, slice_ids=sentence["slice_ids"],
                     restricts_scope_ids=sentence["restricts_scope_ids"], detail="the condition is too weak"),
    ])
    report = apply_audit(first.session_dir, audit, tmp_path / "patched")
    assert target["name"] in report["revoked_atoms"]
    ckpt = json.loads((tmp_path / "patched" / "stage2" / "checkpoint.json").read_text())
    assert target["name"] not in {a["name"] for a in ckpt["approved_atoms"]}


def test_the_latest_approved_condition_grounds_its_scope() -> None:
    from autocedar.atoms import PropertyAtom
    from autocedar.intent_map import IntentMap, MapScope, MapSentence, MapSlice

    imap = IntentMap(scopes=[MapScope("s", "read", "User", "Doc")], slices=[MapSlice("sl", "s")],
                     sentences=[MapSentence("src.n1", "condition", ["sl"])])

    def atom(name, cond):
        return PropertyAtom(name=name, rationale="", plain_english_summary="", source_excerpt="[source_id: src.n1]",
                            constraint_type="condition", action="read", principal_types=["User"],
                            resource_types=["Doc"],
                            reference_cedar=f'permit (principal is User, action == Action::"read", resource is Doc) when {{ {cond} }};')

    old, new = atom("old", "resource.a"), atom("new", "resource.a && resource.b")
    assert imap.grounding([old, new])[("src.n1", "s")].name == "new"


def test_a_missing_scope_with_two_ways_gets_two_slices(tmp_path: Path) -> None:
    spec, doc, common, first = _first_run(tmp_path)
    record = json.loads((first.session_dir / "stage0" / "intent_map.json").read_text())
    a, b = [s["node_id"] for s in record["map"]["sentences"] if s["slice_ids"]][:2]
    audit = PolicyAuditResponse(decision="reject", reason="a scope is missing", findings=[
        AuditFinding(kind="missing_scope", principal_type="User", action="archive", resource_type="WorkOrder",
                     node_ids=[a, b], slice_groups=[[a], [b]], detail="two ways to archive"),
    ])
    apply_audit(first.session_dir, audit, tmp_path / "patched")
    patched = json.loads((tmp_path / "patched" / "stage0" / "intent_map.json").read_text())["map"]
    scope = next(s for s in patched["scopes"] if s["action"] == "archive")
    assert len([x for x in patched["slices"] if x["scope_id"] == scope["id"]]) == 2


def test_a_reslice_rebuilds_a_scopes_ways_and_keeps_its_conditions(tmp_path: Path) -> None:
    spec, doc, common, first = _first_run(tmp_path)
    parts = session_parts(first.session_dir)
    record = json.loads((first.session_dir / "stage0" / "intent_map.json").read_text())
    imap = record["map"]
    scope = imap["scopes"][0]
    nodes = [s["node_id"] for s in imap["sentences"]
             if set(s["slice_ids"]) & {x["id"] for x in imap["slices"] if x["scope_id"] == scope["id"]}]
    audit = PolicyAuditResponse(decision="reject", reason="ways", findings=[
        AuditFinding(kind="reslice_scope", scope_id=scope["id"], slice_groups=[[n] for n in nodes],
                     detail="each sentence is its own way"),
    ])
    report = apply_audit(first.session_dir, audit, tmp_path / "patched")
    assert report["revoked_atoms"] == []
    patched = json.loads((tmp_path / "patched" / "stage0" / "intent_map.json").read_text())["map"]
    assert len([x for x in patched["slices"] if x["scope_id"] == scope["id"]]) == len(nodes)
    ckpt = json.loads((tmp_path / "patched" / "stage2" / "checkpoint.json").read_text())
    assert len(ckpt["approved_atoms"]) == len(parts["approved"])
