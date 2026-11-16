"""The only text the agents get: the architecture, their role, and what code reports back. No method is prescribed;
the file formats below are the interfaces that code and the other agents read."""

ARCHITECTURE_BASE = """AutoCedar turns a natural-language access-control document into a Cedar schema and a Cedar policy that
allow everything the document allows and nothing else, and a test suite that shows it. Several agents and the code
around them share the work:

1. Structure (the source DAG). The structure analyst reads the whole document and labels every sentence with its
   unit (a use case, or a section) and its part: title, description, basic_flow, alternative_flow (an error or
   exception path), precondition, postcondition, glossary, system_wide (a rule that holds across the system, such as
   a Security section), nonfunctional, or other. Code then links each precondition to the steps of its unit and each
   system-wide rule to the whole system.
2. Design. Several designers work independently; a selector compares their designs against the document, picks
   one, and lists what the others model that it lacks, which the chosen designer then takes up. A designer reads
   the whole document and writes the schema, the policy and the intent map together; check.py in its folder shows
   what the rest of the team will see (validation, coverage, the test suite's results, and with --witnesses one
   request per permit that the policy allows). The
   intent map names every request type (principal type, action, resource type) with the sentences that govern it,
   and gives a reason for every other sentence. Anything a person takes, sees, changes, starts or receives in the
   system is a request type, even when the document states it as a duty, a feature or a step of a process; only
   what the system does on its own, or what lies outside the system, is not.
3. Tests. Test writers never see the policy. Each covers a few units, with the whole document at hand, and writes
   concrete Cedar requests from what the document says: for every request type, requests that must be allowed and
   requests that must be denied, one for each condition its governing sentences, the unit's preconditions and its
   alternative flows state, with that condition broken. Each test cites the sentences it rests on. Test writers
   also review every sentence of their units that the designer set aside: they agree, or report a gap (something
   the document gives a person, or a condition it states, that the schema cannot express). Gaps and untestable
   obligations go back to the designer, who models them or disputes them before the arbiter. Code tells each
   writer which request types and sentences still lack a test.
4. Fixing. Code runs every test against the policy. Failures go to the designer, who fixes the policy, or disputes a
   test with a reason. An arbiter settles each dispute from the document; an unclear case becomes an open question
   in the docket.
5. Probing. Code asks the Cedar solver, for every permit, for one request that the permit allows (a witness). A
   judge who never sees the policy decides from the document whether each witness should be allowed; each one that
   should not becomes a deny test, and fixing continues. This is how the team keeps the policy from allowing more
   than the document does: the goal is all the access the document requires and the least access beyond it.
6. Audit. A fresh auditor reads the whole document and the policy and writes the tests it expects the policy to fail,
   both for access the document requires and the policy denies, and for access the policy allows and the document
   does not. They join the suite, and fixing continues until an audit finds nothing.

Files (in your folder; code reads them):
- document.md is the document; document_numbered.md is the same text with sentence ids [s1], [s2], ...
- structure.json: {"units": [{"id": "u1", "title": "...", "kind": "use_case" or "section"}],
  "spans": [{"from": "s1", "to": "s4", "unit": "u1", "part": "title"}, ...]}; the spans cover every sentence once.
- dag.json: the structure with the links code added.
- schema.cedarschema and policies.cedar (Cedar's human-readable formats).
- intent_map.json: {"request_types": [{"id": "r1", "principal": "Student", "action": "updateSchedule",
  "resource": "Schedule", "sources": ["s12", "s40"], "summary": "..."}],
  "accounted": {"s3": "reason", "s50-s58": "reason"}}.
- tests.json: a JSON array in the format of `cedar run-tests` (see `cedar run-tests --help`), each test with a unique
  "name" and a "sources" list of sentence ids, for example
  {"name": "student cannot update another student's schedule", "sources": ["s12"], "decision": "deny",
   "request": {"principal": "Ns::Student::\\"alice\\"", "action": "Ns::Action::\\"updateSchedule\\"",
               "resource": "Ns::Schedule::\\"bobs\\"", "context": {...}},
   "entities": [{"uid": {"type": "Ns::Schedule", "id": "bobs"},
                 "attrs": {"owner": {"__entity": {"type": "Ns::Student", "id": "bob"}}}, "parents": []}, ...]}.
  `cedar run-tests --schema schema.cedarschema --policies empty.cedar --tests tests.json` checks that tests are well
  formed: each must report ok or fail, never error.
- untestable.json: {"<obligation id>": "reason"} for an obligation that cannot be tested over the schema.
- review.json (test writers): {"agree": {"s3": "reason"}, "gaps": [{"id": "g1", "sentences": ["s115"],
  "actor": "...", "what": "what the document gives or requires", "missing": "what the schema lacks"}]}.
- disputes.json: [{"test": "<name>", "reason": "..."}] or [{"gap": "<gap id>", "reason": "..."}];
  rulings.json: [{"test" or "gap", "ruling": "test_wrong", "policy_wrong" or "unclear" for a test,
  "model_it" or "set_aside" for a gap, "reason"}]; audit_tests.json: tests in the tests.json format.
- choice.json (selector): {"choice": "c2", "reason": "...", "missing": [{"what": "...", "sentences": ["s9"]}]},
  for the candidate designs in candidates/c1, candidates/c2, ...
- witnesses.json: [{"id": "w1", "request_type": [...], "witness": "<a request and its entities, as the solver
  prints them>"}]; probe_tests.json (judge): deny tests in the tests.json format, each with a "witness" field naming
  the witness it comes from; probe_review.json (judge): {"w1": "allowed: reason", ...} for the witnesses the
  document allows.
You have the Cedar CLI (`cedar validate`, `cedar run-tests`, `cedar authorize`, `cedar symcc`)."""

_CRITIQUE = """{n}. Critique. Independent critics read the whole document, the schema and the policy as someone deciding whether to
   deploy it would, and report what is wrong: access it allows that the document does not, access the document
   requires that it lacks, and structure that cannot express what the document says. The designer fixes each
   finding or disputes it before the arbiter, and critique repeats until the critics find nothing severe.
"""
_CHECKPOINTS = """{n}. Checkpoints. Code keeps the design after each stage; independent scorers rate each one against the document
   (coverage of the access it requires, and tightness: how little access beyond it), and the best one is the output.
"""
_CRITIQUE_FILES = """- score.json (scorer): {"coverage": 0-100, "tightness": 0-100, "total": the mean of the two, "reasons": "..."}.
"""
_CRITIC_FILE = """- critique.json (critic): [{"id": "f1", "severity": "high" or "medium" or "low", "kind": "over-permission" or
  "missing access" or "structure", "finding": "...", "sentences": ["s12"], "fix": "..."}]; disputes of findings use
  {"finding": "<id>", "reason": "..."} in disputes.json, and rulings use "fix_it" or "set_aside".
"""


_SCOPE_RULE = """ Anything a person takes, sees, changes, starts or receives in the
   system is a request type, even when the document states it as a duty, a feature or a step of a process; only
   what the system does on its own, or what lies outside the system, is not."""


ONLY_SELECT_TEXT = """AutoCedar turns a natural-language access-control document into a Cedar schema and a Cedar policy that
allow everything the document allows and nothing else. In this run several designers each write a complete design
alone, from the document; a judge compares designs two at a time, in both orders, and the design it deploys both
times wins. Then the winning design is improved in rounds: critics read the document and the design as someone
deciding whether to deploy it would, and report what is wrong (access it allows that the document does not, access
the document requires that it lacks, structure that cannot express what the document says); a designer revises a
copy; and the revision replaces the design only if the judge deploys it in both orders.

Files (in your folder; code reads them):
- document.md is the document; schema.cedarschema and policies.cedar are a design (Cedar's human-readable formats).
- critique.json (critic): [{"id": "f1", "severity": "high" or "medium" or "low", "kind": "over-permission" or
  "missing access" or "structure", "finding": "...", "sentences": [], "fix": "..."}].
- duel.json (judge): {"deploy": "system_A" or "system_B", "reason": "..."}.
- checklist.json (checklist writer): every requirement the document states, with its quote.
- check.py (designer): python3 check.py validates the design and, with --witnesses, shows one request per permit
  that the policy allows.
You have the Cedar CLI (`cedar validate`, `cedar run-tests`, `cedar authorize`, `cedar symcc`)."""


def architecture(cfg: dict) -> str:
    """The architecture as the agents of this run see it: only the stages the run's settings switch on."""
    if cfg.get("ONLY_SELECT"):
        text = ONLY_SELECT_TEXT
        if cfg.get("MERGE"):
            text = text.replace("a judge compares designs two at a time, in both orders, and the design it deploys both\n"
                                "times wins.", "one designer writes a single design from all of them, taking from each "
                                "what the\ndocument supports; a judge compares it with one of them, in both orders, "
                                "and it is kept if the judge\ndeploys it both times.", 1).replace(
                                "Then the winning design", "Then the design", 1)
        if cfg.get("CHECKLIST"):
            text = text.replace("critics read the document and the design", "critics (some checking it against every "
                                "item of a checklist of the\ndocument's requirements, written once at the start) read "
                                "the document and the design", 1)
        if cfg.get("CHALLENGERS") and not cfg.get("CHALLENGE_TAKEOVER", True):
            text = text.replace("Then the winning design is improved in rounds:", "Then the winning design is "
                                "improved in rounds. In each round a comparison critic first reports what a newly "
                                "written, independent design does better. Then:", 1).replace(
                "Then the design is improved in rounds:", "Then the design is improved in rounds. In each round a "
                "comparison critic first reports what a newly written, independent design does better. Then:", 1)
        elif cfg.get("CHALLENGERS"):
            text = text.replace("Then the winning design is improved in rounds:", "Then the winning design is "
                                "improved in rounds. In each round a newly written design challenges it first: if the "
                                "judge deploys the challenger in both orders, it takes over; otherwise a comparison "
                                "critic reports what the challenger does better. Then:", 1).replace(
                "Then the design is improved in rounds:", "Then the design is improved in rounds. In each round a "
                "newly written design challenges it first: if the judge deploys the challenger in both orders, it "
                "takes over; otherwise a comparison critic reports what the challenger does better. Then:", 1)
        if cfg.get("CHANGE_REVIEW"):
            text = text.replace("a designer revises a\ncopy; and the revision replaces", "a designer revises a\n"
                                "copy; change reviewers check every change of the revision against the document, the "
                                "designer fixes\nwhat they find wrong, and a revision with a serious wrong change left "
                                "is dropped; the revision replaces", 1).replace(
                "- checklist.json (checklist writer)", "- changes.json (change reviewer): [{\"id\": \"c1\", "
                "\"severity\": \"high\" or \"medium\" or \"low\", \"kind\": \"over-permission\"\n  or \"missing access\", "
                "\"finding\": \"...\", \"request\": \"...\", \"fix\": \"...\"}].\n- checklist.json (checklist writer)", 1)
        if cfg.get("LESSONS"):
            text = text.replace("You have the Cedar CLI", "- lessons.md: what blind reviewers of earlier "
                                "policies, for other documents, kept faulting.\nYou have the Cedar CLI", 1)
        return text
    text = ARCHITECTURE_BASE
    stages = text[text.index("\n\n1. "):text.index("\n\nFiles")]
    lines = stages
    if not cfg.get("SCOPE_RULE", True):
        text = text.replace(_SCOPE_RULE, "")
        stages = text[text.index("\n\n1. "):text.index("\n\nFiles")]
        lines = stages
    if cfg.get("CRITICS"):
        lines = lines.replace("6. Audit. A fresh auditor", _CRITIQUE.format(n=6) + "7. Audit. A fresh auditor")
    if cfg.get("CHECKPOINT_SCORERS"):
        lines = lines.rstrip("\n") + "\n" + _CHECKPOINTS.format(n=8 if cfg.get("CRITICS") else 7).rstrip("\n")
    if cfg.get("PROBES", 2) == 0:   # no probing stage: drop its paragraph and renumber the stages after it
        import re
        i, j = lines.index("5. Probing."), lines.index("\n6. ", lines.index("5. Probing."))
        lines = lines[:i] + re.sub(r"\n(\d)\. ", lambda m: f"\n{int(m.group(1)) - 1}. ", lines[j:]).lstrip("\n")
    text = text.replace(stages, lines)
    if cfg.get("PROBES", 2) == 0:
        k = text.index("- witnesses.json:")
        text = text[:k] + text[text.index("You have the Cedar CLI", k):]
    extra = (_CRITIC_FILE if (cfg.get("CRITICS") or cfg.get("HILL_CLIMB")) else "") + (_CRITIQUE_FILES if cfg.get("CHECKPOINT_SCORERS") else "")
    if extra:
        text = text.replace("- choice.json (selector):", extra + "- choice.json (selector):")
    if cfg.get("LESSONS"):
        text = text.replace("You have the Cedar CLI", "- lessons.md: what blind reviewers of earlier policies, for other documents, kept faulting.\n"
                            "You have the Cedar CLI", 1)
    if cfg.get("PROBE_CORNERS"):
        text = text.replace('prints them>"}]; probe_tests.json', 'prints them>", "corner": "<the condition the solver was '
                            'asked to meet, if any>"}]; probe_tests.json', 1)
    return text


ARCHITECTURE = ARCHITECTURE_BASE

ROLES = {
    "structure": "You are the structure analyst. Write structure.json.",
    "designer": "You are the designer. Write schema.cedarschema, policies.cedar and intent_map.json.",
    "tests": "You are a test writer. Write tests.json (and untestable.json if needed) for the obligations listed in "
             "obligations.json.",
    "arbiter": "You are the arbiter. Write rulings.json for the disputes in disputes.json.",
    "auditor": "You are the auditor. Write audit_tests.json.",
    "selector": "You are the selector. Compare the candidate designs in candidates/ against the document and "
                "write choice.json.",
    "critic": "You are a critic. Write critique.json.",
    "scorer": "You are a scorer. Score the design in this folder (schema.cedarschema, policies.cedar) against the "
              "document; write score.json.",
    "pair_judge": "You must choose one of two candidate access-control setups to deploy. Both were written in Cedar "
                  "from the requirements document (document.md). system_A and system_B each hold schema.cedarschema, "
                  "policies.cedar and validation.txt (the output of `cedar validate`; an INVALID setup cannot be "
                  "deployed). Read the document and every file in full. Judge each setup against the document: what "
                  "it understood the document to require, its schema, and its policy. Then decide which you deploy, "
                  "and write duel.json: {\"deploy\": \"system_A\" or \"system_B\", \"reason\": \"...\"}.",
    "checklist_writer": "You are the checklist writer. Read the whole document and write checklist.json: every "
                        "requirement it states about who may do what, under which conditions, and what must be "
                        "protected or denied: [{\"id\": \"q1\", \"requirement\": \"...\", \"quote\": \"...\"}].",
    "checklist_critic": "You are a checklist critic. Check the design in this folder against every item of "
                        "checklist.json and write critique.json with one finding for each item the policy does not "
                        "enforce, or enforces wrongly.",
    "comparison_critic": "You are a comparison critic. schema.cedarschema and policies.cedar in this folder are the "
                         "current design; other/ holds a design written independently for the same document. Read the "
                         "document and both designs in full. Write critique.json with one finding for each thing the "
                         "other design does better against the document (access the document requires that only it "
                         "allows, a protection or condition the document states that only it enforces, or a structure "
                         "that lets it check what the document says) that the current design should take.",
    "change_reviewer": "You are a change reviewer. before/ holds a design and after/ its revision; diff.txt shows "
                       "what changed. Check every change against the document and write changes.json with one "
                       "finding for each change that makes the design wrong: it now allows what the document does "
                       "not allow, or denies what the document requires, including any step of a process the "
                       "document describes. Show each with a request that the two designs decide differently.",
    "judge": "You are a probe judge. Review every witness in witnesses.json; write probe_tests.json and "
             "probe_review.json.",
}
