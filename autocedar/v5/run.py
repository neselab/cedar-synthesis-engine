"""AutoCedar v5 run: structure (source DAG) -> design (schema, policy, intent map) -> independent tests ->
test-and-fix loop with arbitration -> audits that add tests. Every role is the same model; code enforces the process.

    python -m autocedar.v5.run DOC --out OUT [--model gpt-6-luna] [--effort max] [--workers 3]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from autocedar.charter import cedar
from autocedar.charter.text import number_sentences
from autocedar.v5 import dag as D
from autocedar.v5.agents import run_agent
from autocedar.v5.probe import corner_witnesses, witnesses
from autocedar.v5.prompts import ROLES, architecture
from autocedar.v5.testing import run_tests, well_formed

# Agents work in WORK_ROOT/<run>; set AUTOCEDAR_V5_WORK to move it (default: the system temp folder).
WORK_ROOT = Path(os.environ.get("AUTOCEDAR_V5_WORK") or Path(tempfile.gettempdir()) / "autocedar-v5")
BATCH = 80          # obligations per test writer
DESIGN_TURNS = 4    # designer turns to clear validation and coverage problems
FIX_ROUNDS = 6      # test-and-fix rounds per phase
AUDITS = 4          # audit rounds at most; stop after two clean audits in a row
WORKERS = 3         # agents at once (test writers, candidates, auditors, judges)
COVERAGE_ROUNDS = 3 # rounds of tests, set-aside review and gap modelling before the fix loop
PROBES = 2          # over-permission probe rounds
CANDIDATES = 3      # independent designs before selection
AUDITORS = 3        # independent auditors per audit round
GAP_REVIEW = True   # test writers review set-aside sentences and report gaps
SELECTORS = 1       # independent selectors voting on the candidate designs
PROBE_CORNERS = False  # also probe corners: an attribute naming another principal, a context flag false
CRITICS = 0         # independent critics per critique round (0: no critique stage)
CRITIC_ROUNDS = 2   # critique rounds at most; stop when no high or medium finding remains
CHECKPOINT_SCORERS = 0  # scorers per stage snapshot; the best-scored snapshot is the output (0: last snapshot)
PLAIN_CANDIDATES = 0    # extra candidates written as a lone agent writes them (document and Cedar CLI only)
SCOPE_RULE = True       # the architecture text says what counts as a request type (a hand rule; test it off)
LESSONS = False         # give designers, critics and auditors lessons.md (what earlier blind reviews kept faulting)
PAIR_SELECT = False     # choose candidates and checkpoints by pairwise duels in both letter orders
ONLY_SELECT = False     # best-of-N mode: plain candidates, a selection, and nothing else
HILL_CLIMB = 0          # rounds of critique -> revision -> duel; a revision replaces the champion only if it wins
DUEL_JUDGES = 1         # independent judges per letter order in a duel; the majority decides each order
HILL_ANCHOR = False     # a revision must also beat the design the climb started from
CHECKLIST = False       # a requirement checklist from the document, checked item by item each hill-climb round
CHECKLISTS = 1          # independent checklist writers; each list gets its own checklist critic every round
CHANGE_REPAIRS = 1      # repair attempts after a change review before a revision with a high finding is dropped
CARRY_FAILURES = False  # the next revision is told what a dropped revision broke
CHALLENGERS = 0         # hill-climb rounds that meet a fresh plain design: it takes over if it wins the duel,
                        # otherwise a comparison critic reports what it does better
CHALLENGE_TAKEOVER = True  # a challenger that wins the duel in both orders replaces the champion
FINDINGS_PER_ROUND = 40 # critic findings one revision fixes (high first); fewer = smaller revisions
PLAIN_LESSONS = False   # plain candidates also get the lessons file (LESSONS_FILE) in their folder
LESSONS_FILE = "lessons.md"  # which lessons file LESSONS gives the agents (in this folder)
CHECKLIST_FROM = ""     # reuse these checklist.json files (comma-separated) instead of writing new ones
CHANGE_REVIEW = 0       # reviewers of each revision's changes against the document; one repair, then high = reject
MERGE = False           # best-of-N mode: one design written from all candidates instead of picking one of them
SETTINGS = ("BATCH", "DESIGN_TURNS", "FIX_ROUNDS", "AUDITS", "WORKERS", "COVERAGE_ROUNDS", "PROBES", "CANDIDATES",
            "AUDITORS", "GAP_REVIEW", "SELECTORS", "PROBE_CORNERS",
            "CRITICS", "CRITIC_ROUNDS", "CHECKPOINT_SCORERS", "PLAIN_CANDIDATES", "SCOPE_RULE", "LESSONS",
            "PAIR_SELECT", "ONLY_SELECT", "HILL_CLIMB", "DUEL_JUDGES", "HILL_ANCHOR", "CHECKLIST", "CHECKLISTS",
            "CHANGE_REVIEW", "CHANGE_REPAIRS", "CARRY_FAILURES", "CHECKLIST_FROM", "LESSONS_FILE", "PLAIN_LESSONS",
            "FINDINGS_PER_ROUND", "CHALLENGERS", "CHALLENGE_TAKEOVER", "MERGE")


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return default


class Run:
    def __init__(self, doc: Path, out: Path, model: str, effort: str, start_from: Path | None = None,
                 merge_from: list[Path] | None = None):
        self.out, self.model, self.effort, self.start_from = out, model, effort, start_from
        self.merge_from, self.merge_verdict = merge_from or [], None
        self.work = WORK_ROOT / f"{out.parent.name}_{out.name}"
        if self.work.exists():
            shutil.rmtree(self.work)
        self.work.mkdir(parents=True)
        (out / "transcripts").mkdir(parents=True, exist_ok=True)
        self.text = doc.read_text()
        self.sentences, self.numbered = number_sentences(self.text)
        self.turns, self.docket, self.removed, self.ruling_notes = [], [], [], []
        self.probe_stats: list = []
        self.critique_stats: list = []
        self.snapshots: list = []
        self.chosen_checkpoint = None
        self.hill_history: list = []
        self.repairs = 0
        self.untestable: dict = {}
        self.agreed: dict = {}
        self.gaps: dict = {}
        self.lock = threading.Lock()
        self.t0 = time.time()

    # -- plumbing ---------------------------------------------------------------------------------------------
    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')} +{round(time.time() - self.t0)}s] {msg}"
        with self.lock:
            print(line, flush=True)
            with open(self.out / "run.log", "a") as f:
                f.write(line + "\n")

    def put(self, folder: Path, files: dict) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        base = {"document.md": self.text, "document_numbered.md": self.numbered, "empty.cedar": ""}
        if LESSONS:
            base["lessons.md"] = Path(__file__).with_name(LESSONS_FILE)
        for name, val in {**base, **files}.items():
            dest = folder / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(val, Path):
                if val.exists():
                    shutil.copy(val, dest)
            else:
                dest.write_text(val if isinstance(val, str) else json.dumps(val, indent=1))

    def agent(self, role: str, folder: Path, notes: list[str], files: dict | None = None) -> dict:
        self.put(folder, files or {})
        prompt = "\n\n".join([architecture({k: globals()[k] for k in SETTINGS}),
                                ROLES[role] + " Your folder is the current directory."] +
                             [n for n in notes if n])
        with self.lock:
            n = len(self.turns) + 1
            self.turns.append({"n": n, "role": role, "folder": folder.name})
        (self.out / "transcripts" / f"{n:03d}_{role}_{folder.name}.prompt.md").write_text(prompt)
        self.log(f"turn {n}: {role} ({folder.name})")
        res = run_agent(self.model, self.effort, prompt, folder,
                        self.out / "transcripts" / f"{n:03d}_{role}_{folder.name}.jsonl")
        with self.lock:
            self.turns[n - 1].update(res)
        self.log(f"turn {n}: {role} ({folder.name}) done in {res['seconds']}s, exit {res['exit']}")
        return res

    def quote(self, sids) -> str:
        text = {s["id"]: s["text"] for s in self.sentences}
        return " ".join(f"[{s}] {text.get(s, '')}" for s in sids)

    # -- 1. structure -----------------------------------------------------------------------------------------
    def structure(self) -> dict:
        folder, notes = self.work / "structure", []
        for _ in range(3):
            self.agent("structure", folder, notes)
            st = read_json(folder / "structure.json", {})
            problems = D.structure_problems(st, self.sentences) if st else ["structure.json is missing or not JSON"]
            if not problems:
                break
            notes = ["Code checked structure.json and found:\n- " + "\n- ".join(problems)]
        else:
            st = self.fill_structure(st)
            self.log(f"structure: filled gaps by code after 3 turns: {problems[:3]}")
        dag = D.build_dag(st, self.sentences)
        (self.out / "structure.json").write_text(json.dumps(st, indent=1))
        (self.out / "dag.json").write_text(json.dumps(dag, indent=1))
        parts = {}
        for n in dag["nodes"]:
            parts[n["part"]] = parts.get(n["part"], 0) + 1
        self.log(f"structure: {len(dag['units'])} units, parts {parts}, {len(dag['edges'])} links")
        return dag

    def fill_structure(self, st: dict) -> dict:
        """Last resort: give every unlabelled sentence the label of the sentence before it."""
        ids = [s["id"] for s in self.sentences]
        units = st.get("units") or [{"id": "u0", "title": "document", "kind": "section"}]
        label, prev = {}, (units[0]["id"], "other")
        for sp in st.get("spans", []):
            if sp.get("part") in D.PARTS and sp.get("unit") in {u["id"] for u in units}:
                for s in D.expand(f"{sp.get('from')}-{sp.get('to')}", ids):
                    label.setdefault(s, (sp["unit"], sp["part"]))
        spans = []
        for s in ids:
            prev = label.get(s, prev)
            spans.append({"from": s, "to": s, "unit": prev[0], "part": prev[1]})
        return {"units": units, "spans": spans}

    # -- 2. design --------------------------------------------------------------------------------------------
    @property
    def designer(self) -> Path:
        return self.work / "designer"

    def design_problems(self, dag: dict, folder: Path | None = None) -> list[str]:
        f = folder or self.designer
        s, p = f / "schema.cedarschema", f / "policies.cedar"
        if not (s.exists() and p.exists()):
            return ["schema.cedarschema or policies.cedar is missing"]
        ok, out = cedar.validate(s.read_text(), p.read_text())
        if not ok:
            return ["cedar validate fails:\n" + out[-2500:]]
        intent = read_json(f / "intent_map.json", None)
        if not intent:
            return ["intent_map.json is missing or not JSON"]
        return D.coverage_problems(intent, dag, cedar.schema_triples(s.read_text()))

    def design(self, dag: dict, notes: list[str], folder: Path | None = None) -> None:
        folder = folder or self.designer
        tool = {"dag.json": self.out / "dag.json", "check.py": Path(__file__).with_name("check_tool.py")}
        for _ in range(DESIGN_TURNS):
            self.agent("designer", folder, notes, tool)
            problems = self.design_problems(dag, folder)
            if not problems:
                return
            self.log(f"design ({folder.name}): {len(problems)} problems")
            notes = ["Code checked your files and found:\n- " + "\n- ".join(problems)]
        self.log(f"design ({folder.name}): problems remain after the turn budget")

    def free_design(self, folder: Path) -> None:
        """One design written the way a lone agent writes it: only the document and the Cedar CLI."""
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "input.md").write_text(self.text)
        task = ("You are an access-control engineer. The file input.md in this folder describes an application and "
                "its access-control requirements. Write two files in this folder:\n- schema.cedarschema: a Cedar "
                "schema in Cedar's human-readable schema format;\n- policies.cedar: a Cedar policy set that implements "
                "every requirement over that schema.\nRequests the requirements do not allow must be denied.\nYou can "
                "check your work with the Cedar CLI, for example:\n  cedar validate --schema schema.cedarschema "
                "--policies policies.cedar")
        if PLAIN_LESSONS:
            shutil.copy(Path(__file__).with_name(LESSONS_FILE), folder / "lessons.md")
            task += ("\nlessons.md in this folder lists what blind reviewers of policies written for other documents "
                     "kept faulting.")
        with self.lock:
            n = len(self.turns) + 1
            self.turns.append({"n": n, "role": "free_designer", "folder": folder.name})
        self.log(f"turn {n}: free_designer ({folder.name})")
        res = run_agent(self.model, self.effort, task, folder,
                        self.out / "transcripts" / f"{n:03d}_free_designer_{folder.name}.jsonl")
        with self.lock:
            self.turns[n - 1].update(res)
        self.log(f"turn {n}: free_designer ({folder.name}) done in {res['seconds']}s, exit {res['exit']}")

    def candidates(self, dag: dict) -> None:
        """Several independent designs; a selector picks one and lists what the others model that it lacks."""
        folders = [self.work / f"candidate_{k}" for k in range(1, CANDIDATES + 1)]
        plain = [self.work / f"candidate_plain_{k}" for k in range(1, PLAIN_CANDIDATES + 1)]

        def make(f):
            if f in plain and ONLY_SELECT:   # best-of-N: plain designs only, no intent map
                self.free_design(f)
            elif f in plain:   # first a free design, as a lone agent would write it; then its intent map
                self.free_design(f)
                self.design(dag, ["schema.cedarschema and policies.cedar in your folder are a complete design written "
                                  "without the intent map. Write intent_map.json for it, and change the design only "
                                  "where check.py shows a problem."], f)
            else:
                self.design(dag, [], f)
        folders = folders + plain
        with ThreadPoolExecutor(min(WORKERS, len(folders))) as ex:
            list(ex.map(make, folders))
        if ONLY_SELECT:
            ok = [f for f in folders if (f / "policies.cedar").exists() and (f / "schema.cedarschema").exists() and
                  cedar.validate((f / "schema.cedarschema").read_text(), (f / "policies.cedar").read_text())[0]]
            ok = ok or folders
        else:
            ok = [f for f in folders if not self.design_problems(dag, f)] or folders
        if len(ok) == 1:
            shutil.copytree(ok[0], self.designer, dirs_exist_ok=True)
            return
        if MERGE and ONLY_SELECT:
            self.merge(ok)
            return
        if PAIR_SELECT:
            idx = self.king_of_the_hill(ok, "candidates")
            shutil.copytree(ok[idx], self.designer, dirs_exist_ok=True)
            self.log(f"selector (duels): candidate {ok[idx].name}")
            return
        files = {"dag.json": self.out / "dag.json"}
        for k, f in enumerate(ok, 1):
            for name in ("schema.cedarschema", "policies.cedar", "intent_map.json"):
                files[f"candidates/c{k}/{name}"] = f / name

        def select(j):
            sel = self.work / f"selector_{j}"
            for k in range(1, len(ok) + 1):
                (sel / "candidates" / f"c{k}").mkdir(parents=True, exist_ok=True)
            self.agent("selector", sel, [], files)
            return read_json(sel / "choice.json", {}) or {}
        with ThreadPoolExecutor(min(WORKERS, SELECTORS)) as ex:
            choices = list(ex.map(select, range(1, SELECTORS + 1)))
        votes = []
        for c in choices:
            pick = str(c.get("choice", "c1")).strip().lower().lstrip("c")
            votes.append(int(pick) - 1 if pick.isdigit() and 0 < int(pick) <= len(ok) else 0)
        idx = max(range(len(ok)), key=lambda k: (votes.count(k), -k))
        shutil.copytree(ok[idx], self.designer, dirs_exist_ok=True)
        choice = {"missing": [m for c, v in zip(choices, votes) if v == idx for m in (c.get("missing") or [])]}
        self.log(f"selector: votes {[v + 1 for v in votes]} -> candidate {idx + 1} of {len(ok)}; "
                 f"{len(choice['missing'])} items the others model")
        missing = [m for m in choice.get("missing") or [] if isinstance(m, dict)]
        if missing:
            note = ("Other independent designs model these things that yours does not. Model each one, or explain "
                    "in intent_map.json why the document does not call for it:\n" + "\n".join(
                        f"- {m.get('what', '')} | {self.quote(m.get('sentences', []))}" for m in missing[:60]))
            self.design(dag, [note])

    # -- 3. tests ---------------------------------------------------------------------------------------------
    def batches(self, obls: list[dict], dag: dict) -> list[list[dict]]:
        order = [u["id"] for u in dag["units"]] + ["system", None]
        by_unit: dict = {}
        for o in obls:
            by_unit.setdefault(o.get("unit"), []).append(o)
        out, cur = [], []
        for u in order:
            group = by_unit.get(u, [])
            if not group:
                continue
            if u == "system":
                out.append(group)
                continue
            if cur and len(cur) + len(group) > BATCH:
                out.append(cur)
                cur = []
            cur += group
        if cur:
            out.append(cur)
        return out

    def described(self, obls: list[dict], intent: dict) -> list[dict]:
        rts = {r["id"]: r for r in intent.get("request_types", [])}
        out = []
        for o in obls:
            d = {"id": o["id"], "kind": o["kind"]}
            if o.get("rt"):
                r = rts[o["rt"]]
                d["request_type"] = {k: r.get(k) for k in ("id", "principal", "action", "resource", "summary")}
            if o.get("rts"):
                d["request_types"] = o["rts"]
            if o.get("sentence"):
                d["sentence"] = self.quote([o["sentence"]])
            if o["kind"] == "dismissed":
                d["designer_reason"] = o.get("reason")
            out.append(d)
        return out

    def open_obligations(self, obls: list[dict], suite: list[dict]) -> list[dict]:
        tests = [o for o in obls if o["kind"] != "dismissed"]
        reviewed = set(self.agreed) | {s for g in self.gaps.values() for s in g.get("sentences", [])}
        return (D.unmet(tests, suite, self.untestable) +
                [o for o in obls if o["kind"] == "dismissed" and o["sentence"] not in reviewed])

    def write_batch(self, tag: str, obls: list[dict], intent: dict, suite_before: list[dict]) -> list[dict]:
        folder = self.work / f"tests_{tag}"
        schema = self.designer / "schema.cedarschema"
        files = {"dag.json": self.out / "dag.json", "schema.cedarschema": schema,
                 "intent_map.json": self.designer / "intent_map.json",
                 "obligations.json": self.described(obls, intent)}
        notes = []
        for _ in range(3):
            self.agent("tests", folder, notes, files)
            files = {"schema.cedarschema": schema}
            tests = read_json(folder / "tests.json", [])
            tests = tests if isinstance(tests, list) else []
            untestable = read_json(folder / "untestable.json", {}) or {}
            review = read_json(folder / "review.json", {}) or {}
            agree = review.get("agree") or {}
            gaps = [g for g in (review.get("gaps") or []) if isinstance(g, dict)]
            good, bad = well_formed(schema, tests)
            gap_sents = {s for g in gaps for s in g.get("sentences", [])}
            left = [o for o in D.unmet([o for o in obls if o["kind"] != "dismissed"], good, untestable)] + \
                   [o for o in obls if o["kind"] == "dismissed" and o["sentence"] not in agree
                    and o["sentence"] not in gap_sents]
            if not bad and not left:
                break
            notes = []
            if bad:
                notes.append("Code ran your tests against the empty policy; cedar rejected these:\n- " +
                             "\n- ".join(f"{n}: {e}" for n, e in list(bad.items())[:40]))
            if left:
                notes.append("These obligations are still open (no test, no entry in untestable.json, and for a "
                             "set-aside sentence no entry in review.json):\n- " +
                             "\n- ".join(o["id"] for o in left[:120]))
        with self.lock:
            self.untestable.update({k: v for k, v in untestable.items()})
            self.agreed.update(agree)
            for g in gaps:
                gid = f"{tag}.{g.get('id', len(self.gaps) + 1)}"
                self.gaps[gid] = {**g, "id": gid, "status": "open"}
        self.log(f"tests_{tag}: {len(good)} tests, {len(bad)} rejected, {len(left)} obligations open, "
                 f"{len(untestable)} untestable, {len(agree)} agreed, {len(gaps)} gaps")
        for t in good:
            t["raw_name"], t["origin"], t["name"] = t["name"], f"tests_{tag}", f"{tag}: {t['name']}"
        return good

    def gap_note(self, gaps: list[dict], untestable: dict) -> str:
        parts = []
        if gaps:
            parts.append("Test writers report these gaps: things the document gives a person, or conditions it "
                         "states, that your schema and policy do not express. Model each one, or dispute it in "
                         "disputes.json ({\"gap\": id, \"reason\"}).\n" + "\n".join(
                             f"- {g['id']}: {g.get('actor', '')} | {g.get('what', '')} | missing: "
                             f"{g.get('missing', '')} | {self.quote(g.get('sentences', []))}" for g in gaps[:80]))
        if untestable:
            parts.append("Test writers could not test these obligations over your schema:\n" +
                         "\n".join(f"- {k}: {v}" for k, v in list(untestable.items())[:80]))
        return "\n\n".join(parts)

    def coverage(self, dag: dict, suite: list[dict]) -> list[dict]:
        for c in range(1, COVERAGE_ROUNDS + 1):
            intent = read_json(self.designer / "intent_map.json", {"request_types": []})
            obls = D.obligations(intent, dag) + (D.dismissals(intent, dag) if GAP_REVIEW else [])
            left = self.open_obligations(obls, suite)
            self.log(f"coverage round {c}: {len(obls)} obligations, {len(left)} open")
            if not left:
                break
            seen_gaps, seen_untestable = set(self.gaps), set(self.untestable)
            batches = self.batches(left, dag)
            with ThreadPoolExecutor(WORKERS) as ex:
                parts = list(ex.map(lambda ib: self.write_batch(f"r{c}_{ib[0]}", ib[1], intent, suite),
                                    enumerate(batches, 1)))
            suite = suite + [t for p in parts for t in p]
            new_gaps = [g for k, g in self.gaps.items() if k not in seen_gaps]
            new_untestable = {k: v for k, v in self.untestable.items() if k not in seen_untestable}
            if not new_gaps and not new_untestable:
                continue
            (self.designer / "disputes.json").unlink(missing_ok=True)
            (self.designer / "tests.json").write_text(json.dumps(suite, indent=1))
            self.design(dag, [self.gap_note(new_gaps, new_untestable)] + self.ruling_notes)
            self.ruling_notes = []
            disputes = [d for d in read_json(self.designer / "disputes.json", []) or [] if d.get("gap")]
            if disputes:
                self.arbitrate_gaps(disputes, f"cov{c}")
        return suite

    def arbitrate_gaps(self, disputes: list[dict], tag: str) -> None:
        folder = self.work / f"arbiter_{tag}"
        gaps = [self.gaps[d["gap"]] for d in disputes if d.get("gap") in self.gaps]
        self.agent("arbiter", folder, [], {"dag.json": self.out / "dag.json",
                                           "schema.cedarschema": self.designer / "schema.cedarschema",
                                           "disputes.json": disputes, "gaps.json": gaps})
        model_it = []
        for r in read_json(folder / "rulings.json", []) or []:
            g = self.gaps.get(r.get("gap"))
            if not g:
                continue
            if r.get("ruling") == "set_aside":
                g["status"] = "set_aside"
            else:
                g["status"] = "model_it"
                model_it.append(f"- {g['id']}: {r.get('reason', '')} | {self.quote(g.get('sentences', []))}")
        if model_it:
            self.ruling_notes.append("The arbiter ruled that these gaps must be modelled:\n" + "\n".join(model_it))
        self.log(f"arbiter {tag}: {len(disputes)} gap disputes, {len(model_it)} must be modelled")

    # -- 4. fixing --------------------------------------------------------------------------------------------
    def failure_note(self, failing: list[tuple[dict, dict]]) -> str:
        lines = []
        for t, r in failing[:60]:
            req = t.get("request", {})
            lines.append(f"- {t['name']}: expected {t.get('decision')}, got "
                         f"{r['detail'] if r['status'] == 'fail' else 'an error: ' + r['detail'][:300]}. "
                         f"Request {req.get('principal')} {req.get('action')} {req.get('resource')} "
                         f"context {json.dumps(req.get('context'))[:300]}. Sources: {self.quote(t.get('sources') or [])}")
        more = f"\n({len(failing) - 60} more failures not listed.)" if len(failing) > 60 else ""
        return ("Code ran the test suite (tests.json in your folder) against your policy. These tests fail:\n" +
                "\n".join(lines) + more)

    def repair_suite(self, suite: list[dict]) -> list[dict]:
        """After a schema change, send tests cedar now rejects back to the writer that made them."""
        schema = self.designer / "schema.cedarschema"
        good, bad = well_formed(schema, suite)
        if not bad:
            return suite
        keep = [t for t in suite if t["name"] not in bad]
        broken = [t for t in suite if t["name"] in bad]
        self.repairs += 1
        folder = self.work / f"tests_repair_{self.repairs}"
        prefix = {t["raw_name"]: t["name"].split(": ", 1)[0] for t in broken}
        origin = {t["raw_name"]: t["origin"] for t in broken}
        raw = [{k: v for k, v in t.items() if k not in ("origin", "raw_name")} | {"name": t["raw_name"]}
               for t in broken]
        note = ("The designer changed the schema (schema.cedarschema in your folder). Cedar now rejects the tests in "
                "tests.json:\n- " + "\n- ".join(f"{t['raw_name']}: {bad[t['name']]}" for t in broken[:80]) +
                "\nRewrite tests.json with corrected versions of these tests only, under the same names, keeping "
                "what each test checks.")
        self.agent("tests", folder, [note], {"dag.json": self.out / "dag.json", "schema.cedarschema": schema,
                                              "tests.json": raw, "obligations.json": []})
        fixed, _ = well_formed(schema, read_json(folder / "tests.json", []) or [])
        for t in fixed:
            n = t["name"]
            t["raw_name"], t["origin"], t["name"] = n, origin.get(n, folder.name), f"{prefix.get(n, folder.name)}: {n}"
        keep += [t for t in fixed if t["raw_name"] in prefix]
        for n in set(prefix) - {t["raw_name"] for t in fixed}:
            self.removed.append({"test": n, "why": "rejected by cedar after a schema change"})
        return keep

    def fix(self, dag: dict, suite: list[dict], phase: str) -> list[dict]:
        for rnd in range(1, FIX_ROUNDS + 1):
            suite = self.repair_suite(suite)
            policy = (self.designer / "policies.cedar").read_text()
            res = run_tests(self.designer / "schema.cedarschema", policy, suite)
            failing = [(t, res.get(t["name"], {"status": "error", "detail": "not run"})) for t in suite
                       if res.get(t["name"], {}).get("status") != "ok"]
            self.log(f"{phase} round {rnd}: {len(suite) - len(failing)}/{len(suite)} tests pass")
            if not failing:
                return suite
            (self.designer / "disputes.json").unlink(missing_ok=True)
            (self.designer / "tests.json").write_text(json.dumps(suite, indent=1))
            self.design(dag, [self.failure_note(failing)] + self.ruling_notes)
            self.ruling_notes = []
            disputes = read_json(self.designer / "disputes.json", []) or []
            if disputes:
                suite = self.arbitrate(disputes, suite, f"{phase}_{rnd}")
        return suite

    def arbitrate(self, disputes: list[dict], suite: list[dict], tag: str) -> list[dict]:
        names = {d.get("test") for d in disputes}
        tests = [t for t in suite if t["name"] in names]
        folder = self.work / f"arbiter_{tag}"
        self.agent("arbiter", folder, [], {"dag.json": self.out / "dag.json",
                                           "schema.cedarschema": self.designer / "schema.cedarschema",
                                           "disputes.json": disputes, "disputed_tests.json": tests})
        rulings = {r.get("test"): r for r in read_json(folder / "rulings.json", []) or []}
        keep, upheld = [], []
        for t in suite:
            r = rulings.get(t["name"])
            if r and r.get("ruling") == "policy_wrong":
                upheld.append(f"- {t['name']}: {r.get('reason', '')}")
            if r and r.get("ruling") == "test_wrong":
                self.removed.append({"test": t["name"], "why": "arbiter: test wrong", "reason": r.get("reason")})
            elif r and r.get("ruling") == "unclear":
                self.docket.append({"test": t["name"], "sources": t.get("sources"), "reason": r.get("reason")})
            else:
                keep.append(t)
        if upheld:
            self.ruling_notes = ["The arbiter ruled that the policy is wrong on these disputed tests:\n" +
                                 "\n".join(upheld)]
        self.log(f"arbiter {tag}: {len(disputes)} disputes, {len(suite) - len(keep)} tests removed")
        return keep

    # -- 5. probing ----------------------------------------------------------------------------------------------
    def judge_batch(self, tag: str, ws: list[dict]) -> list[dict]:
        folder = self.work / f"judge_{tag}"
        schema = self.designer / "schema.cedarschema"
        notes, files = [], {"dag.json": self.out / "dag.json", "schema.cedarschema": schema, "witnesses.json": ws}
        for _ in range(2):
            self.agent("judge", folder, notes, files)
            files = {}
            tests = read_json(folder / "probe_tests.json", []) or []
            review = read_json(folder / "probe_review.json", {}) or {}
            good, bad = well_formed(schema, tests if isinstance(tests, list) else [])
            done = set(review) | {t.get("witness") for t in good}
            left = [w["id"] for w in ws if w["id"] not in done]
            if not bad and not left:
                break
            notes = []
            if bad:
                notes.append("Cedar rejected these probe tests:\n- " +
                             "\n- ".join(f"{n}: {e}" for n, e in list(bad.items())[:40]))
            if left:
                notes.append("These witnesses have neither a deny test nor an entry in probe_review.json: " +
                             ", ".join(left))
        for t in good:
            t["raw_name"], t["origin"], t["name"] = t["name"], f"judge_{tag}", f"{tag}: {t['name']}"
        self.log(f"judge_{tag}: {len(ws)} witnesses, {len(good)} deny tests, {len(review)} allowed")
        return good

    def probe(self, dag: dict, suite: list[dict]) -> list[dict]:
        for p in range(1, PROBES + 1):
            schema = self.designer / "schema.cedarschema"
            policy = (self.designer / "policies.cedar").read_text()
            ws = witnesses(schema.read_text(), policy) + (
                corner_witnesses(schema.read_text(), policy) if PROBE_CORNERS else [])
            groups = [ws[i:i + 25] for i in range(0, len(ws), 25)]
            with ThreadPoolExecutor(WORKERS) as ex:
                parts = list(ex.map(lambda ig: self.judge_batch(f"p{p}_{ig[0]}", ig[1]), enumerate(groups, 1)))
            found = [t for part in parts for t in part]
            res = run_tests(schema, policy, found)
            failing = [t for t in found if res.get(t["name"], {}).get("status") != "ok"]
            self.probe_stats.append({"round": p, "witnesses": len(ws), "deny_tests": len(found),
                                     "over_permissions": len(failing)})
            self.log(f"probe {p}: {len(ws)} witnesses, {len(found)} deny tests, {len(failing)} confirmed "
                     f"over-permissions")
            suite = suite + found
            if not failing:
                break
            suite = self.fix(dag, suite, f"probe{p}")
        return suite

    # -- 6. critique -------------------------------------------------------------------------------------------
    def critique(self, dag: dict, suite: list[dict]) -> list[dict]:
        for c in range(1, CRITIC_ROUNDS + 1):
            files = {"dag.json": self.out / "dag.json", "schema.cedarschema": self.designer / "schema.cedarschema",
                     "policies.cedar": self.designer / "policies.cedar",
                     "intent_map.json": self.designer / "intent_map.json"}

            def one(k):
                folder = self.work / f"critic_{c}_{k}"
                self.agent("critic", folder, [], files)
                got = read_json(folder / "critique.json", []) or []
                return [{**f, "id": f"c{c}.{k}.{f.get('id', i)}"} for i, f in enumerate(got, 1) if isinstance(f, dict)]
            with ThreadPoolExecutor(min(WORKERS, CRITICS)) as ex:
                found = [f for part in ex.map(one, range(1, CRITICS + 1)) for f in part]
            severe = [f for f in found if str(f.get("severity", "")).lower() in ("high", "medium")]
            self.critique_stats.append({"round": c, "findings": len(found), "severe": len(severe)})
            self.log(f"critique {c}: {len(found)} findings, {len(severe)} high or medium")
            if not severe:
                break
            note = ("Independent critics read the document and your design as someone deciding whether to deploy it. "
                    "Fix each finding, or dispute it in disputes.json ({\"finding\": id, \"reason\"}):\n" + "\n".join(
                        f"- {f['id']} [{f.get('severity')}, {f.get('kind')}] {f.get('finding', '')} | fix: "
                        f"{f.get('fix', '')} | {self.quote(f.get('sentences', []))}" for f in severe[:80]))
            (self.designer / "disputes.json").unlink(missing_ok=True)
            (self.designer / "tests.json").write_text(json.dumps(suite, indent=1))
            self.design(dag, [note])
            disputes = [d for d in read_json(self.designer / "disputes.json", []) or [] if d.get("finding")]
            if disputes:
                folder = self.work / f"arbiter_crit{c}"
                self.agent("arbiter", folder, [], {"dag.json": self.out / "dag.json",
                                                   "schema.cedarschema": self.designer / "schema.cedarschema",
                                                   "policies.cedar": self.designer / "policies.cedar",
                                                   "disputes.json": disputes, "findings.json": severe})
                fix = [r for r in read_json(folder / "rulings.json", []) or [] if r.get("ruling") == "fix_it"]
                if fix:
                    self.design(dag, ["The arbiter ruled that these findings must be fixed:\n" + "\n".join(
                        f"- {r.get('finding')}: {r.get('reason', '')}" for r in fix)])
            suite = self.fix(dag, suite, f"crit{c}")
        return suite

    # -- 7. audit ---------------------------------------------------------------------------------------------
    def audit(self, dag: dict, suite: list[dict]) -> list[dict]:
        clean = 0
        for a in range(1, AUDITS + 1):
            schema = self.designer / "schema.cedarschema"
            files = {"dag.json": self.out / "dag.json", "schema.cedarschema": schema,
                     "policies.cedar": self.designer / "policies.cedar",
                     "intent_map.json": self.designer / "intent_map.json"}

            def one(k):
                folder = self.work / f"audit_{a}_{k}"
                self.agent("auditor", folder, [], files)
                got, rej = well_formed(schema, read_json(folder / "audit_tests.json", []) or [])
                for t in got:
                    t["raw_name"], t["origin"], t["name"] = t["name"], folder.name, f"audit{a}.{k}: {t['name']}"
                return got, rej
            with ThreadPoolExecutor(min(WORKERS, AUDITORS)) as ex:
                outs = list(ex.map(one, range(1, AUDITORS + 1)))
            found = [t for got, _ in outs for t in got]
            bad = {n: e for _, rej in outs for n, e in rej.items()}
            res = run_tests(schema, (self.designer / "policies.cedar").read_text(), found)
            failing = [t for t in found if res.get(t["name"], {}).get("status") != "ok"]
            self.log(f"audit {a}: {len(found)} tests ({len(bad)} rejected), {len(failing)} fail")
            suite = suite + found
            if not failing:
                clean += 1
                if clean >= 2:
                    break
                continue
            clean = 0
            suite = self.fix(dag, suite, f"audit{a}")
        return suite

    # -- pairwise duels (Luna agreed with the external reviewers on 10 of 10 known pairs) ----------------------
    def duel(self, a: Path, b: Path, tag: str) -> str:
        """'a', 'b' or 'split': a design wins only if a majority of DUEL_JUDGES judges deploys it in each letter
        order."""
        order_winner = []
        for order, (x, y) in (("ab", (a, b)), ("ba", (b, a))):
            files = {}
            for letter, src in (("A", x), ("B", y)):
                for n in ("schema.cedarschema", "policies.cedar"):
                    files[f"system_{letter}/{n}"] = src / n
                ok, out = cedar.validate((src / "schema.cedarschema").read_text(), (src / "policies.cedar").read_text())
                files[f"system_{letter}/validation.txt"] = "VALID\n" if ok else "INVALID: cedar validate fails.\n" + out[-1500:]

            def judge(j):
                folder = self.work / (f"duel_{tag}_{order}" + (f"_{j}" if DUEL_JUDGES > 1 else ""))
                for letter in ("A", "B"):
                    (folder / f"system_{letter}").mkdir(parents=True, exist_ok=True)
                self.agent("pair_judge", folder, [], files)
                d = str((read_json(folder / "duel.json", {}) or {}).get("deploy", "")).strip()
                pick = d[-1:].upper() if d else ""
                return x if pick == "A" else y if pick == "B" else None
            with ThreadPoolExecutor(min(WORKERS, DUEL_JUDGES)) as ex:
                votes = list(ex.map(judge, range(1, DUEL_JUDGES + 1)))
            na, nb = votes.count(a), votes.count(b)
            order_winner.append(a if na > nb else b if nb > na else None)
        if order_winner == [a, a]:
            return "a"
        if order_winner == [b, b]:
            return "b"
        return "split"

    def king_of_the_hill(self, dirs: list[Path], tag: str) -> int:
        """Index of the design that survives: the champion meets each challenger in turn and loses its place only
        to a challenger that wins in both letter orders."""
        champ, log = 0, []
        for i in range(1, len(dirs)):
            r = self.duel(dirs[champ], dirs[i], f"{tag}_{champ + 1}v{i + 1}")
            log.append(f"{champ + 1} v {i + 1}: {r}")
            if r == "b":
                champ = i
        self.log(f"duels {tag}: " + "; ".join(log) + f" -> {champ + 1}")
        return champ

    def review_changes(self, before: Path, after: Path, tag: str) -> list[dict]:
        """Findings of CHANGE_REVIEW independent reviewers: changes from before to after that make the design wrong
        against the document, each with a request that shows it."""
        import difflib
        diff = "".join("".join(difflib.unified_diff((before / n).read_text().splitlines(True),
                                                    (after / n).read_text().splitlines(True), f"before/{n}",
                                                    f"after/{n}")) for n in ("schema.cedarschema", "policies.cedar"))
        files = {"diff.txt": diff}
        for side, src in (("before", before), ("after", after)):
            for n in ("schema.cedarschema", "policies.cedar"):
                files[f"{side}/{n}"] = src / n

        def one(k):
            folder = self.work / f"change_review_{tag}_{k}"
            for side in ("before", "after"):
                (folder / side).mkdir(parents=True, exist_ok=True)
            self.agent("change_reviewer", folder, [], files)
            got = read_json(folder / "changes.json", []) or []
            return [f for f in got if isinstance(f, dict) and str(f.get("severity", "")).lower() in ("high", "medium")]
        with ThreadPoolExecutor(min(WORKERS, CHANGE_REVIEW)) as ex:
            found = [f for part in ex.map(one, range(1, CHANGE_REVIEW + 1)) for f in part]
        self.log(f"change review {tag}: {len(found)} wrong changes "
                 f"({sum(1 for f in found if str(f.get('severity')).lower() == 'high')} high)")
        return found

    # -- hill climbing: revise the champion; keep a revision only if it wins the duel in both orders ----------------
    def hill_climb(self, dag: dict | None) -> None:
        champ = self.work / "champion_0"
        shutil.copytree(self.designer, champ, dirs_exist_ok=True)
        start = champ
        history, failed = [], []
        lists = []
        if CHECKLIST:   # once: every requirement the document states, with its quotes, by each independent writer
            def write(k):
                folder = self.work / ("checklist" + (f"_{k}" if CHECKLISTS > 1 else ""))
                self.agent("checklist_writer", folder, [], {})
                return folder / "checklist.json"
            if CHECKLIST_FROM:   # the same checklists as an earlier run, so two runs differ only in what is tested
                lists = [Path(x) for x in CHECKLIST_FROM.split(",") if Path(x).exists()]
            else:
                with ThreadPoolExecutor(min(WORKERS, CHECKLISTS)) as ex:
                    lists = [c for c in ex.map(write, range(1, CHECKLISTS + 1)) if c.exists()]
            self.log(f"checklist: {', '.join(str(len(read_json(c, []) or [])) for c in lists)} requirements")
        rivals = []
        if CHALLENGERS:   # independent plain designs, each met by the champion in one round
            folders = [self.work / f"challenger_{k}" for k in range(1, CHALLENGERS + 1)]
            with ThreadPoolExecutor(min(WORKERS, len(folders))) as ex:
                list(ex.map(self.free_design, folders))
            rivals = [f for f in folders if (f / "policies.cedar").exists() and (f / "schema.cedarschema").exists()
                      and cedar.validate((f / "schema.cedarschema").read_text(), (f / "policies.cedar").read_text())[0]]
            self.log(f"challengers: {len(rivals)} of {len(folders)} valid")
        for r in range(1, HILL_CLIMB + 1):
            rival = rivals[r - 1] if r <= len(rivals) else None
            if rival is not None and CHALLENGE_TAKEOVER:   # a design that wins in both orders replaces the champion
                if self.duel(champ, rival, f"challenge{r}") == "b":
                    champ = rival
                    history.append(f"{r}: challenger {rival.name} takes over")
                    rival = None
            files = {"schema.cedarschema": champ / "schema.cedarschema", "policies.cedar": champ / "policies.cedar",
                     "check.py": Path(__file__).with_name("check_tool.py")}

            def one(job):
                kind, k = job
                if kind == "critic":
                    folder = self.work / f"hill_critic_{r}_{k}"
                    self.agent("critic", folder, [], files)
                elif kind == "compare":
                    folder = self.work / f"hill_compare_{r}"
                    self.agent("comparison_critic", folder, [], {
                        **files, "other/schema.cedarschema": rival / "schema.cedarschema",
                        "other/policies.cedar": rival / "policies.cedar"})
                else:
                    folder = self.work / f"hill_checker_{r}_{k}"
                    self.agent("checklist_critic", folder, [], {**files, "checklist.json": lists[k - 1]})
                got = read_json(folder / "critique.json", []) or []
                return [f for f in got if isinstance(f, dict)]
            jobs = [("critic", 1), ("critic", 2)] + [("checker", k) for k in range(1, len(lists) + 1)] + \
                ([("compare", 1)] if rival is not None else [])
            with ThreadPoolExecutor(min(WORKERS, len(jobs))) as ex:
                found = [f for part in ex.map(one, jobs) for f in part]
            severe = [f for f in found if str(f.get("severity", "")).lower() in ("high", "medium")] or found
            severe = sorted(severe, key=lambda f: str(f.get("severity", "")).lower() != "high")[:FINDINGS_PER_ROUND]
            if not severe:
                history.append(f"{r}: no findings")
                break
            cand = self.work / f"revision_{r}"
            shutil.copytree(champ, cand, dirs_exist_ok=True)
            note = ("schema.cedarschema and policies.cedar in your folder are the current best design. Independent "
                    "critics read it against the document; revise the design to fix what they found, where the "
                    "document supports them:\n" + "\n".join(
                        f"- [{f.get('severity')}, {f.get('kind')}] {f.get('finding', '')} | fix: {f.get('fix', '')}"
                        for f in severe[:40]))
            if failed:   # what earlier revisions of this design broke, so this one does not repeat it
                note += ("\nEarlier revisions of this design were dropped because these changes were wrong; do not "
                         "repeat them:\n" + "\n".join(f"- {w.get('finding', '')}" for w in failed[-20:]))
            if dag:
                self.design(dag, [note], cand)
            else:
                self.agent("designer", cand, [note], {"check.py": Path(__file__).with_name("check_tool.py")})
            valid = lambda: (cand / "policies.cedar").exists() and cedar.validate(
                (cand / "schema.cedarschema").read_text(), (cand / "policies.cedar").read_text())[0]
            ok, wrong = valid(), []
            if ok and CHANGE_REVIEW:   # every change the revision makes, checked against the document; one repair
                wrong = self.review_changes(champ, cand, f"{r}")
                for attempt in range(CHANGE_REPAIRS):
                    if not wrong:
                        break
                    note = ("Change reviewers compared your revision (this folder) with the design before it "
                            "(before/) and found these changes wrong. Fix them where the document supports "
                            "the reviewers, and keep the rest of the revision:\n" + "\n".join(
                                f"- [{w.get('severity')}, {w.get('kind')}] {w.get('finding', '')} | request: "
                                f"{w.get('request', '')} | fix: {w.get('fix', '')}" for w in wrong[:40]))
                    kept = {n: (cand / n).read_text() for n in ("schema.cedarschema", "policies.cedar")}
                    self.agent("designer", cand, [note], {"check.py": Path(__file__).with_name("check_tool.py"),
                                                          "before/schema.cedarschema": champ / "schema.cedarschema",
                                                          "before/policies.cedar": champ / "policies.cedar"})
                    if not valid():   # a repair that breaks validation is undone; the reviewed version stands
                        for n, text in kept.items():
                            (cand / n).write_text(text)
                        break
                    wrong = self.review_changes(champ, cand, f"{r}" + "bcdef"[attempt])
                wrong = [w for w in wrong if str(w.get("severity", "")).lower() == "high"]
                if wrong and CARRY_FAILURES:
                    failed += wrong
            verdict = self.duel(champ, cand, f"hill{r}") if ok and not wrong else "a"
            anchored = verdict
            if verdict == "b" and HILL_ANCHOR and champ != start:   # also better than where the climb started
                anchored = self.duel(start, cand, f"hill{r}_anchor")
            history.append(f"{r}: {len(severe)} findings, revision {'invalid' if not ok else verdict}"
                           + (f" ({len(wrong)} wrong changes left)" if wrong else "")
                           + (f", against the start {anchored}" if anchored != verdict else ""))
            if verdict == "b" and anchored == "b":
                champ = cand
        for f in ("schema.cedarschema", "policies.cedar", "intent_map.json"):
            if (champ / f).exists():
                shutil.copy(champ / f, self.designer / f)
        self.hill_history = history
        self.log(f"hill climb: {'; '.join(history)}; final champion {champ.name}")

    # -- checkpoints --------------------------------------------------------------------------------------------
    def snapshot(self, tag: str) -> None:
        import hashlib
        files = ("schema.cedarschema", "policies.cedar", "intent_map.json")
        h = hashlib.sha1(b"".join((self.designer / f).read_bytes() for f in files if (self.designer / f).exists()))
        if h.hexdigest() in {x["hash"] for x in self.snapshots}:
            return
        d = self.work / "snapshots" / f"{len(self.snapshots) + 1}_{tag}"
        d.mkdir(parents=True, exist_ok=True)
        for f in files:
            if (self.designer / f).exists():
                shutil.copy(self.designer / f, d / f)
        self.snapshots.append({"tag": tag, "dir": str(d), "hash": h.hexdigest()})

    def select_checkpoint(self, dag: dict) -> None:
        """Independent scorers rate every distinct snapshot blind (coverage and tightness, 0-100); the best one is
        the output."""
        valid = [x for x in self.snapshots if cedar.validate((Path(x["dir"]) / "schema.cedarschema").read_text(),
                                                              (Path(x["dir"]) / "policies.cedar").read_text())[0]]
        if len(valid) < 2:
            return
        if PAIR_SELECT:
            best = self.king_of_the_hill([Path(x["dir"]) for x in valid], "checkpoints")
            for f in ("schema.cedarschema", "policies.cedar", "intent_map.json"):
                shutil.copy(Path(valid[best]["dir"]) / f, self.designer / f)
            self.chosen_checkpoint = valid[best]["tag"]
            return
        jobs = [(i, k) for i in range(len(valid)) for k in range(1, CHECKPOINT_SCORERS + 1)]

        def one(job):
            i, k = job
            folder = self.work / f"scorer_{i + 1}_{k}"
            src = Path(valid[i]["dir"])
            self.agent("scorer", folder, [], {"schema.cedarschema": src / "schema.cedarschema",
                                              "policies.cedar": src / "policies.cedar"})
            sc = read_json(folder / "score.json", {}) or {}
            try:
                return i, float(sc.get("total"))
            except (TypeError, ValueError):
                return i, None
        with ThreadPoolExecutor(WORKERS) as ex:
            got = list(ex.map(one, jobs))
        means = []
        for i, x in enumerate(valid):
            vals = [v for j, v in got if j == i and v is not None]
            x["score"] = round(sum(vals) / len(vals), 1) if vals else None
            means.append(x["score"] if x["score"] is not None else -1)
        best = max(range(len(valid)), key=lambda i: (means[i], i))
        for f in ("schema.cedarschema", "policies.cedar", "intent_map.json"):
            shutil.copy(Path(valid[best]["dir"]) / f, self.designer / f)
        self.chosen_checkpoint = valid[best]["tag"]
        self.log("checkpoints: " + ", ".join(f"{x['tag']}={x.get('score')}" for x in valid) +
                 f" -> {valid[best]['tag']}")

    def merge(self, dirs: list[Path]) -> None:
        """One design written from several; it replaces the first of them only if it wins the duel in both orders."""
        self.designer.mkdir(parents=True, exist_ok=True)
        files = {"check.py": Path(__file__).with_name("check_tool.py")}
        for k, src in enumerate(dirs, 1):
            (self.designer / "candidates" / f"c{k}").mkdir(parents=True, exist_ok=True)
            for name in ("schema.cedarschema", "policies.cedar"):
                files[f"candidates/c{k}/{name}"] = src / name
        note = ("candidates/ holds several complete designs for this document, written independently. Write "
                "schema.cedarschema and policies.cedar for one design that takes from each what the document "
                "supports, and leaves out what it does not.")
        self.agent("designer", self.designer, [note], files)
        ref = self.work / "best_single"
        ref.mkdir(parents=True, exist_ok=True)
        for name in ("schema.cedarschema", "policies.cedar"):
            shutil.copy(dirs[0] / name, ref / name)
        ok = (self.designer / "policies.cedar").exists() and cedar.validate(
            (self.designer / "schema.cedarschema").read_text(), (self.designer / "policies.cedar").read_text())[0]
        verdict = self.duel(ref, self.designer, "merge") if ok else "a"
        self.log(f"merge: valid={ok}; against the first candidate: {verdict}")
        if verdict != "b":   # keep the first candidate unless the merge wins in both orders
            for name in ("schema.cedarschema", "policies.cedar"):
                shutil.copy(ref / name, self.designer / name)
        self.merge_verdict = verdict

    # -- run --------------------------------------------------------------------------------------------------
    def run(self) -> dict:
        if self.merge_from:   # merge mode: one design written from several strong ones; a duel checks it
            self.merge(self.merge_from)
            self.start_from = self.designer
        if self.start_from:   # polish mode: an existing design, then duel-gated hill climbing; nothing else
            self.designer.mkdir(parents=True, exist_ok=True)
            if self.start_from != self.designer:
                for name in ("schema.cedarschema", "policies.cedar"):
                    shutil.copy(self.start_from / name, self.designer / name)
            if HILL_CLIMB:
                self.hill_climb(None)
            f = self.designer
            for name in ("schema.cedarschema", "policies.cedar"):
                shutil.copy(f / name, self.out / name)
            ok, _ = cedar.validate((f / "schema.cedarschema").read_text(), (f / "policies.cedar").read_text())
            summary = {"model": self.model, "effort": self.effort, "seconds": round(time.time() - self.t0),
                       "valid": ok, "mode": "merge" if self.merge_from else "polish",
                       "start_from": str(self.start_from), "merge_from": [str(x) for x in self.merge_from],
                       "merge_verdict": self.merge_verdict, "turns": self.turns,
                       "tests": 0, "passing": 0, "hill_climb": self.hill_history}
            (self.out / "summary.json").write_text(json.dumps(summary, indent=1))
            shutil.copytree(self.work, self.out / "folders", dirs_exist_ok=True)
            self.log(f"done: polish, valid={ok}, {len(self.turns)} turns, {summary['seconds']}s")
            return summary
        if ONLY_SELECT:   # best-of-N plain designs chosen by pairwise duels; nothing else
            self.candidates({"nodes": [], "units": [], "edges": []})
            if HILL_CLIMB:
                self.hill_climb(None)
            f = self.designer
            for name in ("schema.cedarschema", "policies.cedar"):
                shutil.copy(f / name, self.out / name)
            ok, _ = cedar.validate((f / "schema.cedarschema").read_text(), (f / "policies.cedar").read_text())
            summary = {"model": self.model, "effort": self.effort, "seconds": round(time.time() - self.t0),
                       "valid": ok, "mode": "only_select", "merge_verdict": self.merge_verdict, "turns": self.turns, "tests": 0, "passing": 0,
                       "hill_climb": self.hill_history}
            (self.out / "summary.json").write_text(json.dumps(summary, indent=1))
            shutil.copytree(self.work, self.out / "folders", dirs_exist_ok=True)
            self.log(f"done: only_select, valid={ok}, {len(self.turns)} turns, {summary['seconds']}s")
            return summary
        dag = self.structure()
        self.candidates(dag)
        self.snapshot("design")
        suite = self.coverage(dag, [])
        self.snapshot("coverage")
        suite = self.fix(dag, suite, "fix")
        self.snapshot("fix")
        suite = self.probe(dag, suite)
        self.snapshot("probe")
        if CRITICS:
            suite = self.critique(dag, suite)
            self.snapshot("critique")
        suite = self.audit(dag, suite)
        self.snapshot("audit")
        if CHECKPOINT_SCORERS or PAIR_SELECT:
            self.select_checkpoint(dag)
        if HILL_CLIMB:
            self.hill_climb(dag)
        intent = read_json(self.designer / "intent_map.json", {"request_types": []})
        return self.finish(dag, suite, D.obligations(intent, dag) + D.dismissals(intent, dag))

    def finish(self, dag: dict, suite: list[dict], obls: list[dict]) -> dict:
        f = self.designer
        for name in ("schema.cedarschema", "policies.cedar", "intent_map.json"):
            if (f / name).exists():
                shutil.copy(f / name, self.out / name)
        res = run_tests(f / "schema.cedarschema", (f / "policies.cedar").read_text(), suite)
        passing = sum(r["status"] == "ok" for r in res.values())
        (self.out / "tests.json").write_text(json.dumps(suite, indent=1))
        (self.out / "docket.json").write_text(json.dumps(self.docket, indent=1))
        (self.out / "removed_tests.json").write_text(json.dumps(self.removed, indent=1))
        valid, _ = cedar.validate((f / "schema.cedarschema").read_text(), (f / "policies.cedar").read_text())
        summary = {"model": self.model, "effort": self.effort, "seconds": round(time.time() - self.t0),
                   "valid": valid, "tests": len(suite), "passing": passing, "obligations": len(obls),
                   "docket": len(self.docket), "removed_tests": len(self.removed), "probes": self.probe_stats, "critiques": self.critique_stats,
                   "checkpoints": [{k: x.get(k) for k in ("tag", "score")} for x in self.snapshots],
                   "chosen_checkpoint": self.chosen_checkpoint, "hill_climb": self.hill_history,
                   "gaps": len(self.gaps), "agreed_set_asides": len(self.agreed),
                   "design_problems": self.design_problems(dag)[:5], "turns": self.turns}
        (self.out / "summary.json").write_text(json.dumps(summary, indent=1))
        shutil.copytree(self.work, self.out / "folders", dirs_exist_ok=True)
        self.log(f"done: valid={valid}, {passing}/{len(suite)} tests pass, {len(self.turns)} turns, "
                 f"{summary['seconds']}s, docket {len(self.docket)}")
        return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("doc")
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", default="gpt-6-luna")
    ap.add_argument("--effort", default="max")
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--set", action="append", default=[], help="NAME=VALUE for a setting in SETTINGS")
    ap.add_argument("--start-from", default=None, help="polish an existing design (folder with schema and policy)")
    ap.add_argument("--merge-from", default=None, help="comma-separated design folders to merge (first = reference)")
    a = ap.parse_args()
    g = globals()
    if a.workers is not None:
        g["WORKERS"] = a.workers
    for kv in a.set:
        k, v = kv.split("=", 1)
        if k not in SETTINGS:
            raise SystemExit(f"unknown setting {k}; settings: {SETTINGS}")
        g[k] = (v.lower() in ("1", "true", "yes")) if isinstance(g[k], bool) else type(g[k])(v)
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / "settings.json").write_text(json.dumps({k: g[k] for k in SETTINGS} | {"model": a.model,
                                                                                  "effort": a.effort}, indent=1))
    Run(Path(a.doc).resolve(), out, a.model, a.effort,
        Path(a.start_from).resolve() if a.start_from else None,
        [Path(x).resolve() for x in a.merge_from.split(",")] if a.merge_from else None).run()


if __name__ == "__main__":
    main()
