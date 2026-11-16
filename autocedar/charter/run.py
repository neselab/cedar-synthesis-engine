"""AutoCedar v4 (Charter pipeline), prototype.

    uv run python -m autocedar.charter.run DOC.md --out OUT [--schema SCHEMA] \
        [--writer claude-cli:claude-sonnet-5-5] [--checker codex:gpt-6.1-sol] [--effort medium]

Stages: Charter (writer) -> Sweep (checker, against the text, with deterministic coverage checks) -> schema (given:
frozen; else written from the Charter) -> Two-Author Drafting: Policy (writer) and Contract (checker) ->
Invariants (deterministic lints) -> Arbitration (SymCC finds every disagreement; both families judge it against the
text; policy or contract is fixed, or it goes to the Docket) -> Cross-Examination (checker audits the whole policy;
two clean rounds in a row). Everything unresolved goes to the Docket. Provenance: @charter annotations.
"""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path

from autocedar.charter import cedar as C
from autocedar.charter import prompts as P
from autocedar.charter.text import extract_cedar, extract_json, number_sentences
from autocedar.llm import LLMClient

SCHEMA_PROMPT = P.SCHEMA


class Run:
    def __init__(self, doc: str, out: Path, schema: str | None, writer: str, checker: str, effort: str):
        self.out = out
        out.mkdir(parents=True, exist_ok=True)
        (out / "raw").mkdir(exist_ok=True)
        self.sentences, self.spec = number_sentences(doc)
        self.sids = [s["id"] for s in self.sentences]
        self.given_schema = schema is not None
        self.schema = schema
        self.roles = {"writer": writer, "checker": checker, "witness": writer}
        self.effort = effort
        self.calls = 0
        self.docket: list[dict] = []
        self.settled: list[dict] = []
        self.t0 = time.time()
        (out / "sentences.json").write_text(json.dumps(self.sentences, indent=1))

    # ---------------------------------------------------------------- model calls
    def log(self, msg: str) -> None:
        line = f"[{time.time() - self.t0:7.1f}s] {msg}"
        print(line, flush=True)
        with open(self.out / "run.log", "a") as f:
            f.write(line + "\n")

    def ask(self, role: str, system: str, user: str, name: str) -> str:
        provider, model = self.roles[role].split(":", 1)
        llm = LLMClient(provider=provider, model=model, effort=self.effort, max_tokens=16000)
        t = time.time()
        text = llm._call_text(system_prompt=system, spec_text=self.spec, user_turn=user)
        self.calls += 1
        (self.out / "raw" / f"{self.calls:03d}_{role}_{name}.txt").write_text(text)
        self.log(f"call {self.calls} {role} {name} {time.time() - t:.0f}s")
        return text

    def ask_json(self, role: str, system: str, user: str, name: str):
        text = self.ask(role, system, user, name)
        try:
            return extract_json(text)
        except ValueError:
            text = self.ask(role, system, user + "\n\nYour last answer had no valid JSON object. Return only the JSON.", name + "_retry")
            return extract_json(text)

    def save(self, name: str, obj) -> None:
        p = self.out / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj, indent=1))

    def schema_block(self) -> str:
        if not self.schema:
            return "No schema yet."
        acts = "\n".join(f"- {a}: principal {p}, resource {r}" for p, a, r in C.schema_triples(self.schema))
        return f"Cedar schema:\n```cedarschema\n{self.schema}\n```\nSchema actions:\n{acts}"

    # ---------------------------------------------------------------- Charter and Sweep
    def coverage_problems(self, ch: dict) -> list[dict]:
        """Deterministic accounting: every sentence and every schema action ends in a named state."""
        cited = set()
        for key in ("actors", "resources", "actions", "rules", "role_ladders", "defaults", "examples",
                    "never_allowed", "non_rules", "questions"):
            for item in ch.get(key) or []:
                cited.update(item.get("sources") or [])
        issues = []
        missing = [s for s in self.sids if s not in cited and not self.sentences[self.sids.index(s)]["text"].startswith("```")]
        if missing:
            issues.append({"kind": "unaccounted", "sentence_ids": missing,
                           "problem": "These sentences are cited by no item. Give each a rule, example, question, "
                                      "default, ladder or a non_rules entry with a reason."})
        for r in ch.get("rules") or []:
            if r.get("scope") == "general" and not r.get("reach"):
                issues.append({"kind": "reach", "charter_ids": [r.get("id")],
                               "problem": "A general rule must list every action it reaches."})
        if self.schema:
            acts = {a for _p, a, _r in C.schema_triples(self.schema)}
            named = set()
            for r in ch.get("rules") or []:
                named.update(r.get("actions") or []); named.update(r.get("reach") or [])
            named.update(n.get("action") for n in ch.get("never_allowed") or [])
            bare = lambda a: re.sub(r'^.*Action::"(.*)"$', r"\1", a or "")
            named = {bare(a) for a in named}
            lost = sorted(acts - named)
            if lost:
                issues.append({"kind": "action", "problem": "These schema actions are in no rule, no general rule's "
                               "reach, and not in never_allowed: " + ", ".join(lost)})
            unknown = sorted(a for a in named - acts if a)
            if unknown and self.given_schema:
                issues.append({"kind": "action", "problem": "These actions are not in the given schema; use its "
                               "names: " + ", ".join(unknown)})
        return issues

    def charter(self, rounds: int = 3) -> dict:
        ch = self.ask_json("writer", P.CHARTER, self.schema_block() + "\n\nWrite the Charter.", "charter")
        for rnd in range(1, rounds + 1):
            det = self.coverage_problems(ch)
            sweep = self.ask_json("checker", P.SWEEP, self.schema_block() + "\n\nCharter:\n```json\n"
                                  + json.dumps(ch, indent=1) + "\n```", f"sweep{rnd}")
            issues = det + list(sweep.get("issues") or [])
            self.save(f"charter_r{rnd}.json", ch)
            self.save(f"sweep_r{rnd}.json", {"deterministic": det, "checker": sweep})
            self.log(f"sweep {rnd}: {len(det)} automatic, {len(sweep.get('issues') or [])} from the checker")
            if not issues:
                break
            if rnd == rounds:
                for i in issues:
                    self.docket.append({"kind": "charter_issue_open", **i})
                break
            ch = self.ask_json("writer", P.CHARTER_REVISE, self.schema_block() + "\n\nYour Charter:\n```json\n"
                               + json.dumps(ch, indent=1) + "\n```\nProblems:\n```json\n" + json.dumps(issues, indent=1)
                               + "\n```", f"charter_revise{rnd}")
            for rej in ch.pop("rejected", []) or []:
                self.docket.append({"kind": "charter_issue_rejected_by_writer", **rej})
        for q in ch.get("questions") or []:
            self.docket.append({"kind": "question", **q})
        self.save("charter.json", ch)
        return ch

    # ---------------------------------------------------------------- schema
    def make_schema(self, ch: dict) -> None:
        if self.schema:
            return
        user = "Charter:\n```json\n" + json.dumps(ch, indent=1) + "\n```"
        for attempt in range(3):
            text = self.ask("writer", SCHEMA_PROMPT, user, f"schema{attempt}")
            m = re.search(r"```cedarschema\s*\n(.*?)```", text, re.S)
            schema = (m.group(1) if m else extract_cedar(text)).strip() + "\n"
            ok, err = C.validate_schema(schema)
            if ok:
                self.schema = schema
                self.save("schema.cedarschema", schema)
                return
            user += f"\n\nYour schema failed Cedar's check:\n{err}\nReturn the corrected schema."
        raise RuntimeError("no valid schema")

    # ---------------------------------------------------------------- policy
    def valid_policy(self, text: str, system: str, user: str, name: str) -> str:
        policy = extract_cedar(text)
        for attempt in range(3):
            ok, err = C.validate(self.schema, policy)
            if ok:
                return policy
            text = self.ask("writer", system, user + f"\n\nYour policy:\n```cedar\n{policy}```\nCedar validation "
                            f"failed:\n{err}\nReturn the whole corrected policy.", f"{name}_validate{attempt}")
            policy = extract_cedar(text)
        ok, err = C.validate(self.schema, policy)
        if not ok:
            raise RuntimeError("policy does not validate: " + err[-500:])
        return policy

    def draft_policy(self, ch: dict) -> str:
        user = self.schema_block() + "\n\nCharter:\n```json\n" + json.dumps(ch, indent=1) + "\n```\nWrite the policy set."
        return self.valid_policy(self.ask("writer", P.POLICY, user, "policy"), P.POLICY, user, "policy")

    def fix_policy(self, ch: dict, policy: str, items: list[dict], name: str) -> str:
        user = (self.schema_block() + "\n\nCharter:\n```json\n" + json.dumps(ch, indent=1) + "\n```\nYour policy:\n"
                f"```cedar\n{policy}```\nItems to fix:\n```json\n{json.dumps(items, indent=1)}\n```")
        return self.valid_policy(self.ask("writer", P.POLICY_FIX, user, name), P.POLICY_FIX, user, name)

    # ---------------------------------------------------------------- contract
    def term_problem(self, t: dict) -> str:
        triples = C.schema_triples(self.schema)
        key = (t.get("principal_type"), (t.get("action") or "").split('"')[-2] if '"' in (t.get("action") or "") else t.get("action"), t.get("resource_type"))
        if key not in triples:
            return f"{key} is not a schema signature; use one of the schema's (principal type, action, resource type)."
        if not (t.get("cedar") or "").strip():
            return ""
        ok, err = C.validate(self.schema, t["cedar"])
        return "" if ok else "Cedar validation failed: " + err[-800:]

    def draft_contract(self, ch: dict) -> list[dict]:
        # The Contract writer reads the document and the schema only, never the Charter: an independent reading.
        user = self.schema_block() + "\n\nWrite the Contract."
        terms = self.ask_json("checker", P.CONTRACT, user, "contract").get("terms") or []
        return self.repair_terms(ch, terms)

    def repair_terms(self, ch: dict, terms: list[dict]) -> list[dict]:
        for t in terms:
            if '"' in (t.get("action") or ""):
                t["action"] = t["action"].split('"')[-2]
        bad = [(t, p) for t in terms if (p := self.term_problem(t))]
        if bad:
            items = [{"term": t, "problem": p} for t, p in bad]
            fixed = self.ask_json("checker", P.CONTRACT_FIX, self.schema_block() + "\n\nTerms to fix:\n```json\n" + json.dumps(items, indent=1)
                                  + "\n```", "contract_fix").get("terms") or []
            by_id = {t["id"]: t for t in fixed if "id" in t}
            terms = [by_id.get(t.get("id"), t) for t in terms]
            for t in terms:
                if '"' in (t.get("action") or ""):
                    t["action"] = t["action"].split('"')[-2]
        out = []
        for t in terms:
            p = self.term_problem(t)
            if not (t.get("cedar") or "").strip():
                continue
            if p:
                self.docket.append({"kind": "contract_term_invalid", "term": t.get("id"), "problem": p[:400]})
                continue
            out.append(t)
        return out

    # ---------------------------------------------------------------- invariants (deterministic lints)
    def lints(self, ch: dict, policy: str) -> list[dict]:
        pols = C.policies(policy)
        items = []
        cited = set()
        for p in pols.values():
            cited.update(x.strip() for x in (p.get("annotations", {}).get("charter") or "").split(",") if x.strip())
        for r in ch.get("rules") or []:
            if r.get("id") and r["id"] not in cited:
                items.append({"lint": "emission", "rule": r["id"],
                              "problem": f"Charter rule {r['id']} is implemented by no policy (no @charter annotation names it)."})
        never = {n.get("action") for n in ch.get("never_allowed") or []}
        permitted = set()
        for p in pols.values():
            if p.get("effect") != "permit":
                continue
            a = p.get("action", {})
            if a.get("op") == "All":
                permitted.add("*")
            for e in ([a.get("entity")] if a.get("entity") else []) + (a.get("entities") or []):
                permitted.add(e.get("id"))
        if "*" not in permitted:
            for _p, act, _r in C.schema_triples(self.schema):
                if act not in permitted and act not in never:
                    items.append({"lint": "action_without_permit", "action": act,
                                  "problem": f"No policy permits {act}, and the Charter does not say it is never allowed."})
        return items

    # ---------------------------------------------------------------- arbitration
    def disagreements(self, policy: str, terms: list[dict]) -> list[dict]:
        out = []
        for t in terms:
            if t.get("contested"):
                continue
            holds, text = C.check(self.schema, t["principal_type"], t["action"], t["resource_type"], t["kind"], policy, t["cedar"])
            if holds is None:
                t["check_error"] = text[-300:]
            elif not holds:
                what = {"floor": "The contract says this request must be allowed; the policy denies it.",
                        "ceiling": "The policy allows this request; the contract says it may not be allowed.",
                        "invariant": "The policy allows this request; the contract says it must never be allowed."}[t["kind"]]
                out.append({"id": t["id"], "kind": t["kind"], "what": what, "term": {k: t.get(k) for k in
                            ("charter_ids", "sources", "principal_type", "action", "resource_type", "cedar", "description")},
                            "solver": text[:1800]})
        return out

    def arbitrate(self, ch: dict, policy: str, terms: list[dict], rounds: int, tag: str) -> str:
        for rnd in range(1, rounds + 1):
            dis = self.disagreements(policy, terms)
            self.save(f"arbitration_{tag}{rnd}.json", dis)
            self.log(f"arbitration {tag}{rnd}: {len(dis)} disagreements of {sum(1 for t in terms if not t.get('contested'))} terms")
            if not dis:
                return policy
            batch = dis[:16]
            user = (self.schema_block() + f"\n\nPolicy:\n```cedar\n{policy}```\nDisagreements:\n```json\n"
                    + json.dumps(batch, indent=1) + "\n```")
            votes = {}
            for role in ("writer", "checker"):
                for r in self.ask_json(role, P.ARBITER, user, f"arbiter_{role}_{tag}{rnd}").get("rulings") or []:
                    votes.setdefault(r.get("id"), []).append(r)
            policy_items, contract_items = [], []
            by_id = {t["id"]: t for t in terms}
            for d in batch:
                vs = votes.get(d["id"], [])
                verdicts = {v.get("verdict") for v in vs}
                if len(vs) == 2 and len(verdicts) == 1 and verdicts != {"ambiguous"}:
                    v = vs[0]
                    self.settled.append({"request": d["solver"][:600], "decision": v.get("decision"),
                                         "quote": v.get("quote"), "sources": d["term"].get("sources")})
                    if v["verdict"] == "policy_wrong":
                        policy_items.append({"request": d["solver"][:1200], "policy_does": "deny" if d["kind"] == "floor" else "allow",
                                             "should": v.get("decision"), "quote": v.get("quote"), "reason": v.get("reason"),
                                             "charter_ids": d["term"].get("charter_ids")})
                    else:
                        contract_items.append({"term": by_id[d["id"]], "problem": "Judged wrong against the text: "
                                               + (vs[0].get("reason") or "") + " / " + (vs[1].get("reason") or ""),
                                               "solver": d["solver"][:800]})
                else:
                    by_id[d["id"]]["contested"] = True
                    self.docket.append({"kind": "contested", "term": d["id"], "what": d["what"],
                                        "description": d["term"].get("description"), "sources": d["term"].get("sources"),
                                        "rulings": vs})
            self.save(f"rulings_{tag}{rnd}.json", votes)
            if policy_items:
                policy = self.fix_policy(ch, policy, policy_items, f"policy_fix_{tag}{rnd}")
            if contract_items:
                fixed = self.ask_json("checker", P.CONTRACT_FIX, self.schema_block() + "\n\nTerms to fix:\n```json\n"
                                      + json.dumps(contract_items, indent=1) + "\n```", f"contract_fix_{tag}{rnd}").get("terms") or []
                fixed = self.repair_terms(ch, fixed) if fixed else []
                fmap = {t["id"]: t for t in fixed}
                removed = {c["term"]["id"] for c in contract_items} - set(fmap)
                terms[:] = [fmap.get(t["id"], t) for t in terms if t["id"] not in removed]
            self.save("policy.cedar", policy)
            self.save("contract.json", terms)
        rest = self.disagreements(policy, terms)
        for d in rest:
            self.docket.append({"kind": "disagreement_open", "term": d["id"], "what": d["what"],
                                "description": d["term"].get("description"), "sources": d["term"].get("sources")})
        return policy

    # ---------------------------------------------------------------- witnesses
    def witness_drafts(self, n: int = 3) -> list[str]:
        """Independent drafts written alone from the document and the schema (no Charter, no Contract)."""
        out = []
        for i in range(n):
            user = self.schema_block() + "\n\nWrite the Cedar policy set."
            policy = extract_cedar(self.ask("witness", P.WITNESS, user, f"witness{i}"))
            for attempt in range(2):
                ok, err = C.validate(self.schema, policy)
                if ok:
                    break
                policy = extract_cedar(self.ask("witness", P.WITNESS, user + f"\n\nYour policy:\n```cedar\n{policy}```"
                                                f"\nCedar validation failed:\n{err}\nReturn the whole corrected policy.",
                                                f"witness{i}_validate{attempt}"))
            if C.validate(self.schema, policy)[0]:
                out.append(policy)
                self.save(f"witness{i}.cedar", policy)
            else:
                self.log(f"witness {i} invalid; left out")
        return out

    def witness_disagreements(self, policy: str, witnesses: list[str]) -> list[dict]:
        out = []
        for wi, w in enumerate(witnesses):
            for p, a, r in C.schema_triples(self.schema):
                for kind, what in (("floor", "The draft allows this request; the policy denies it."),
                                   ("ceiling", "The policy allows this request; the draft denies it.")):
                    holds, text = C.check(self.schema, p, a, r, kind, policy, w)
                    if holds is False:
                        out.append({"id": f"W{wi}-{a}-{kind}", "witness": wi, "action": a, "principal_type": p,
                                    "resource_type": r, "kind": kind, "what": what, "solver": text[:1500]})
        return out

    def arbitrate_witnesses(self, ch: dict, policy: str, witnesses: list[str], rounds: int = 2) -> str:
        decided = set()
        for rnd in range(1, rounds + 1):
            dis = [d for d in self.witness_disagreements(policy, witnesses) if (d["action"], d["kind"]) not in decided]
            self.save(f"witness_disagreements_r{rnd}.json", dis)
            self.log(f"witnesses {rnd}: {len(dis)} disagreements")
            if not dis:
                return policy
            # one disagreement per (action, direction) per round: the same gap across drafts is one question
            seen, batch = set(), []
            for d in dis:
                if (d["action"], d["kind"]) not in seen:
                    seen.add((d["action"], d["kind"])); batch.append(d)
            batch = batch[:24]
            for d in batch:
                decided.add((d["action"], d["kind"]))
            user = (self.schema_block() + f"\n\nPolicy:\n```cedar\n{policy}```\nDisagreements:\n```json\n"
                    + json.dumps(batch, indent=1) + "\n```")
            votes = {}
            for role in ("writer", "checker"):
                for r in self.ask_json(role, P.WITNESS_ARBITER, user, f"witness_arbiter_{role}_r{rnd}").get("rulings") or []:
                    votes.setdefault(r.get("id"), []).append(r)
            self.save(f"witness_rulings_r{rnd}.json", votes)
            items = []
            for d in batch:
                vs = votes.get(d["id"], [])
                verdicts = {v.get("verdict") for v in vs}
                if len(vs) == 2 and verdicts == {"policy_wrong"}:
                    items.append({"request": d["solver"][:1200], "policy_does": "deny" if d["kind"] == "floor" else "allow",
                                  "should": vs[0].get("decision"), "quote": vs[0].get("quote"), "reason": vs[0].get("reason")})
                elif not (len(vs) == 2 and verdicts == {"draft_wrong"}):
                    self.docket.append({"kind": "witness_contested", "id": d["id"], "what": d["what"], "rulings": vs})
            if not items:
                return policy
            policy = self.fix_policy(ch, policy, items, f"policy_fix_witness{rnd}")
            self.save("policy.cedar", policy)
        return policy

    # ---------------------------------------------------------------- cross-examination
    def cross_examine(self, ch: dict, policy: str, terms: list[dict], rounds: int = 5) -> str:
        clean = 0
        for rnd in range(1, rounds + 1):
            user = self.schema_block() + f"\n\nPolicy:\n```cedar\n{policy}```"
            res = self.ask_json("checker", P.CROSS_EXAM, user, f"cross_exam{rnd}")
            self.save(f"cross_exam_r{rnd}.json", res)
            findings = res.get("findings") or []
            self.log(f"cross-examination {rnd}: {res.get('verdict')} with {len(findings)} findings")
            if not findings:
                clean += 1
                if clean == 2:
                    return policy
                continue
            clean = 0
            if rnd == rounds:
                for f in findings:
                    self.docket.append({"kind": "cross_exam_open", **f})
                return policy
            policy = self.fix_policy(ch, policy, [{"request": f.get("request"), "should": f.get("expected"),
                                                   "reason": f.get("problem"), "sentence_ids": f.get("sentence_ids")}
                                                  for f in findings], f"policy_fix_cx{rnd}")
            policy = self.arbitrate(ch, policy, terms, 2, f"cx{rnd}_")
        return policy

    # ---------------------------------------------------------------- whole run
    def run(self) -> dict:
        ch = self.charter()
        self.make_schema(ch)
        self.save("schema.cedarschema", self.schema)
        policy = self.draft_policy(ch)
        terms = self.draft_contract(ch)
        self.save("policy_draft.cedar", policy)
        self.save("contract_draft.json", terms)
        self.log(f"drafts: policy {len(C.policies(policy))} policies, contract {len(terms)} terms")
        for rnd in range(1, 3):
            lints = self.lints(ch, policy)
            self.save(f"lints_{rnd}.json", lints)
            if not lints:
                break
            self.log(f"invariants {rnd}: {len(lints)} lint findings; fixing")
            policy = self.fix_policy(ch, policy, lints, f"policy_fix_lints{rnd}")
        policy = self.arbitrate(ch, policy, terms, 4, "r")
        witnesses = self.witness_drafts(3)
        policy = self.arbitrate_witnesses(ch, policy, witnesses)
        policy = self.arbitrate(ch, policy, terms, 2, "w")
        policy = self.cross_examine(ch, policy, terms)
        final_lints = self.lints(ch, policy)
        for l in final_lints:
            self.docket.append({"kind": "lint_open", **l})
        trace = {}
        for name, p in C.policies(policy).items():
            for cid in (p.get("annotations", {}).get("charter") or "").split(","):
                if cid.strip():
                    trace.setdefault(cid.strip(), []).append(name)
        self.save("policy.cedar", policy)
        self.save("contract.json", terms)
        self.save("docket.json", self.docket)
        self.save("trace.json", {"rule_to_policies": trace,
                                 "rule_sources": {r.get("id"): r.get("sources") for r in ch.get("rules") or []}})
        summary = {"calls": self.calls, "seconds": round(time.time() - self.t0), "policies": len(C.policies(policy)),
                   "terms": len(terms), "contested": sum(1 for t in terms if t.get("contested")),
                   "docket": len(self.docket), "final_lints": len(final_lints),
                   "roles": self.roles, "effort": self.effort, "schema_given": self.given_schema}
        self.save("summary.json", summary)
        self.log(f"done: {summary}")
        return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("doc")
    ap.add_argument("--out", required=True)
    ap.add_argument("--schema")
    ap.add_argument("--writer", default="claude-cli:claude-sonnet-5-5")
    ap.add_argument("--checker", default="claude-cli:claude-sonnet-5-5")
    ap.add_argument("--effort", default="medium")
    a = ap.parse_args()
    schema = Path(a.schema).read_text() if a.schema else None
    Run(Path(a.doc).read_text(), Path(a.out), schema, a.writer, a.checker, a.effort).run()


if __name__ == "__main__":
    main()
