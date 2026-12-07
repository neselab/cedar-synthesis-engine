"""Atom review by the model when no person reviews (``--model-review``).

Batch runs used to approve any atom whose Cedar passed the symbolic checks, so
an atom that misread its requirement, for example by attaching it to the wrong
action, entered the target unexamined. The model reviewer instead judges each
atom against the full requirements document and rejects misreadings with a
reason, which the pipeline's repair planner then acts on.

Model review is not human approval: every decision it returns leaves
``intent_acknowledged_by_user`` false and records ``review_channel: model``.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from autocedar.atoms import PropertyAtom, to_dict
from autocedar.corpus import AtomDecision
from autocedar.intent_map import IntentMap, MapObjectionQuestion, PermissionsQuestion, SliceQuestion


class ModelReviewer:
    """Atom reviewer that asks the model whether each atom matches the requirements."""

    def __init__(self, llm: Any, spec_text: str) -> None:
        self.llm = llm
        self.spec_text = spec_text
        self.schema_text = ""
        self.approved: list[PropertyAtom] = []
        # Reviews made in one batched call, kept until the pipeline asks for each atom.
        self._stored: dict[str, Any] = {}

    def schema_ready(self, schema_text: str) -> None:
        self.schema_text = schema_text

    def _key(self, atom: Any) -> str:
        payload = json.dumps(to_dict(atom), sort_keys=True, default=str) + "\0" + self.schema_text
        return hashlib.sha256(payload.encode()).hexdigest()

    def prefetch(self, atoms: list[Any], minimum: int = 2) -> int:
        """Review several atoms in one call; each later ``__call__`` on the same atom uses its review.

        The review is the same judgement on the same atom and schema: an atom
        that changes before it is asked about (a repair, a new schema) misses
        the store and is reviewed on its own. Returns how many were stored.
        """
        todo = [
            a for a in atoms
            if not isinstance(a, (IntentMap, SliceQuestion, PermissionsQuestion, MapObjectionQuestion))
            and not (isinstance(a, PropertyAtom) and not a.symbolic_verified)
            and self._key(a) not in self._stored
        ]
        if len(todo) < max(minimum, 1):
            return 0
        try:
            if len(todo) == 1:
                # One atom: the same single-atom review the pipeline would ask for, made early.
                reviews = {todo[0].name: self.llm.review_atom_against_requirements(
                    atom=todo[0], spec_text=self.spec_text, schema_text=self.schema_text,
                    approved_atoms=list(self.approved),
                )}
            elif hasattr(self.llm, "review_atoms_batch"):
                reviews = self.llm.review_atoms_batch(
                    atoms=todo, spec_text=self.spec_text, schema_text=self.schema_text,
                    approved_atoms=list(self.approved),
                )
            else:
                return 0
        except Exception:
            return 0  # each atom is then reviewed on its own
        stored = 0
        for atom in todo:
            review = reviews.get(getattr(atom, "name", ""))
            if review is not None:
                self._stored[self._key(atom)] = review
                stored += 1
        return stored

    def answer_permissions_batch(self, question: PermissionsQuestion) -> dict[str, AtomDecision]:
        """The permissions question for each scope, in one call. Approve means yes for that scope."""
        answers = self.llm.answer_permissions_batch(question=question, outline=question.outline or self.spec_text)
        reviewer = ":".join(x for x in (getattr(self.llm, "_provider", ""), getattr(self.llm, "_model", "")) if x)
        out: dict[str, AtomDecision] = {}
        for scope in question.scopes:
            answer = answers.get(scope.id)
            if answer is None:
                continue
            delta = {"review_channel": "model", "model_review": answer.reason}
            if reviewer:
                delta["review_model"] = reviewer
            out[scope.id] = AtomDecision(
                atom_name=f"permissions_complete:{scope.id}",
                action="approve" if answer.complete else "reject",
                reason="" if answer.complete else f"Model review: {answer.reason}",
                intent_acknowledged_by_user=False,
                symbolic_verified=False,
                edit_delta=delta,
            )
        return out

    def __call__(self, atom: Any) -> AtomDecision:
        # Cedar that fails the checks cannot enter the target whatever it means.
        if isinstance(atom, PropertyAtom) and not atom.symbolic_verified:
            log = atom.symbolic_verification_log or []
            failed = [str(line) for line in log if "FAILED" in str(line)] or [str(line) for line in log[:3]]
            return AtomDecision(
                atom_name=atom.name,
                action="reject",
                reason="Symbolic verification failed; the atom cannot enter the target. "
                + " ".join(failed),
                intent_acknowledged_by_user=False,
                symbolic_verified=False,
                edit_delta={"review_channel": "model"},
            )

        if isinstance(atom, IntentMap):
            review = self.llm.review_intent_map(
                intent_map=atom,
                outline=atom.outline or self.spec_text,
            )
        elif isinstance(atom, SliceQuestion):
            review = self.llm.answer_slice_question(
                question=atom,
                outline=atom.outline or self.spec_text,
            )
        elif isinstance(atom, PermissionsQuestion):
            review = self.llm.answer_permissions_question(
                question=atom,
                outline=atom.outline or self.spec_text,
            )
        elif isinstance(atom, MapObjectionQuestion):
            review = self.llm.answer_map_objection(
                question=atom,
                outline=atom.outline or self.spec_text,
            )
        elif self._key(atom) in self._stored:
            review = self._stored.pop(self._key(atom))
        else:
            review = self.llm.review_atom_against_requirements(
                atom=atom,
                spec_text=self.spec_text,
                schema_text=self.schema_text,
                approved_atoms=self.approved,
            )
        delta = {"review_channel": "model", "model_review": review.reason}
        reviewer = ":".join(x for x in (getattr(self.llm, "_provider", ""), getattr(self.llm, "_model", "")) if x)
        if reviewer:
            delta["review_model"] = reviewer
        objections = getattr(review, "objections", None)
        if objections:
            delta["map_objections"] = [o.model_dump() for o in objections]
        if review.decision == "approve":
            if isinstance(atom, PropertyAtom):
                self.approved.append(atom)
            return AtomDecision(
                atom_name=getattr(atom, "name", "?"),
                action="approve",
                intent_acknowledged_by_user=False,
                symbolic_verified=getattr(atom, "symbolic_verified", False),
                edit_delta=delta,
            )
        return AtomDecision(
            atom_name=getattr(atom, "name", "?"),
            action="reject",
            reason=f"Model review: {review.reason}",
            intent_acknowledged_by_user=False,
            symbolic_verified=getattr(atom, "symbolic_verified", False),
            edit_delta=delta,
        )
