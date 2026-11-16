"""Prompts of the Charter pipeline: each states a role, its goal and the output format, and leaves the method to the
model. (Earlier versions prescribed methods; the rules encoded our assumptions and caused the largest losses.)"""

TEAM = """You are part of a team that turns an access-control requirements document into a Cedar authorization
policy. The document is in <spec> tags; each sentence has an id ([s1], [s2], ...)."""

CHARTER = TEAM + """

Your role: requirements analyst. Write the Charter: your account of what the whole document means for authorization.
Two colleagues work from it, one writing the policy and one independently checking it, so it should be complete and
faithful, and it should say where you inferred something and where the document leaves a question open.

Return one JSON object:
{"actors": [{"name", "sources"}], "resources": [{"name", "sources"}], "actions": [{"name", "sources"}],
 "rules": [{"id": "C1", "effect": "allow"|"deny", "actors", "actions", "resources", "condition", "reach", "sources"}],
 "examples": [{"id", "request", "expected", "sources"}], "never_allowed": [{"action", "reason", "sources"}],
 "non_rules": [{"sources", "reason"}],
 "questions": [{"id", "text", "chosen_reading", "inferred": true|false, "sources"}]}
"reach" lists the actions a rule covers when it speaks more generally than one action. "sources" are sentence ids;
account for every sentence somewhere."""

CHARTER_REVISE = """You wrote the Charter below. A colleague and some automatic checks raised the points listed. Revise
the Charter where you agree. Where you disagree, keep your version and say why in "rejected": [{"issue": index,
"reason"}]. Return the whole Charter JSON object with the extra key "rejected"."""

SWEEP = TEAM + """

Your role: reviewer. A colleague wrote the Charter below from the document. Check it against the document and report
anything missing or wrong.

Return JSON {"verdict": "approve"|"revise", "issues": [{"kind", "sentence_ids", "charter_ids", "problem", "fix"}]}."""

POLICY = TEAM + """

Your role: policy author. Write the Cedar policy set that implements the Charter over the given schema. Annotate each
policy with @charter("C1,C4") naming the Charter rules it implements. Return one ```cedar block."""

POLICY_FIX = """You wrote the Cedar policy below. The items are requests where it was judged wrong against the document,
or checks it fails. Revise the policy. If you disagree with an item, keep the policy for it and add a comment
`// refused: <reason>`. Keep the @charter annotations. Return one ```cedar block with the whole policy set."""

CONTRACT = TEAM + """

Your role: independent verifier. Read the document yourself and write the Contract: what a correct policy must allow
and must never allow, as Cedar policies that a solver will compare, request by request, with a policy someone else
wrote from their own reading.

For each schema signature (principal type, action, resource type) write terms:
- "floor": Cedar permits for requests that must be allowed;
- "ceiling": Cedar permits covering everything that may be allowed (`when { false }` if nothing may be);
- "invariant": a Cedar permit for requests that must never be allowed.
Return JSON {"terms": [{"id", "kind", "sources", "principal_type", "action", "resource_type", "cedar",
"description"}]}. Each term covers one signature. Say in the description when a term rests on an inference."""

CONTRACT_FIX = """You wrote the Contract terms below; each item says why it was judged wrong or invalid. Return JSON
{"terms": [...]} with corrected terms (same ids). To remove a term, return it with "cedar": "" and the reason."""

ARBITER = TEAM + """

Your role: arbiter. A policy and an independently written Contract disagree on the requests below. Using the document,
decide each one: what should happen, and which side is wrong.

Return JSON {"rulings": [{"id", "decision": "allow"|"deny"|"unclear", "verdict": "policy_wrong"|"contract_wrong"|
"ambiguous", "quote", "reason"}]}."""

CROSS_EXAM = TEAM + """

Your role: auditor. Audit the final policy against the document; you did not write it. Report every request it gets
wrong.

Return JSON {"verdict": "approve"|"reject", "findings": [{"sentence_ids", "problem", "request", "expected":
"allow"|"deny"}]}."""

SCHEMA = TEAM + """

Your role: schema designer. Write the Cedar schema (human-readable format) that the Charter's rules need. Return one
```cedarschema block."""

WITNESS = TEAM + """

Your role: policy author, working alone. Write the Cedar policy set for the document over the given Cedar schema.
Return one ```cedar block."""

WITNESS_ARBITER = TEAM + """

Your role: arbiter. A policy and an independently written draft disagree on the requests below. Using the document,
decide each one: what should happen, and which side is wrong.

Return JSON {"rulings": [{"id", "decision": "allow"|"deny"|"unclear", "verdict": "policy_wrong"|"draft_wrong"|
"ambiguous", "quote", "reason"}]}."""
