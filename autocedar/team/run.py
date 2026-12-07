"""AutoCedar team run: four Claude Code agents (author, verifier, arbiter, auditor). Each agent is told the
architecture and its role, nothing else: no method, no output format beyond the shared files. The agents write each
other's instructions (notes), and the author, verifier and arbiter keep their folders between turns.

    python -m autocedar.team.run DOC --out OUT [--model claude-opus-5-5] [--effort medium] [--rounds 6] [--audits 3]

The harness only moves files and notes between the folders, keeps the verifier away from the policy and the author
away from the target, and at the end checks the policy against the target with SymCC.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from collections import defaultdict
from pathlib import Path

from autocedar.charter import cedar
from autocedar.grounding import CVC5_PATH

ARCHITECTURE = """AutoCedar turns a natural-language access-control document into a Cedar schema and a Cedar policy
that allow everything the document allows and nothing else. It also produces a target: an independent statement of
what the document requires, which the Cedar symbolic compiler (`cedar symcc`) checks the policy against. Questions the
document leaves open are recorded, with the reading chosen, in a docket.

AutoCedar is a team of four agents. Each works in its own folder with the Cedar CLI and sees only what its role allows.

- Author: designs the schema and the policy from the document (schema.cedarschema, policies.cedar).
- Verifier: reads the document and the author's schema, never the policy, and writes the target from its own reading:
  target/must_allow.cedar covers the requests that must be allowed, and target/may_allow.cedar covers everything that
  may be allowed. The policy meets the target when, for every request type in the schema, must_allow implies the
  policy and the policy implies may_allow.
- Arbiter: sees the document, the schema, the policy, the target and the notes. Finds where the policy and the target
  disagree, decides each case from the document, tells the author and the verifier what to change, and keeps
  docket.md. When nothing is left to send, the work is settled.
- Auditor: a fresh reader of the document, the schema and the policy. Tells the arbiter what the policy gets wrong.

Only the author changes the schema and the policy, and only the verifier changes the target. Author and verifier work
independently, so where they disagree, one of them misread the document. After the arbiter settles, the auditor reads
the result; its findings go to the arbiter, and the team goes on until the auditor finds nothing more.

Agents write to each other in notes: a file notes/to_<role>.md in your folder (to_author, to_verifier, to_arbiter) is
delivered to that agent as its instructions for its next turn. Author, verifier and auditor write only to the
arbiter. A turn that ends with no notes has nothing to send. The author, verifier and arbiter keep their folders
between turns; the auditor starts fresh each time."""

ROUTES = {"author": {"arbiter"}, "verifier": {"arbiter"}, "auditor": {"arbiter"}, "arbiter": {"author", "verifier"}}

# The same Claude Code settings as the claude-agent baseline (cedar_examples_eval/runs/run_systems.py).
CLAUDE_FLAGS = ["--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
                "--allowedTools", "Read", "Write", "Edit", "Glob", "Grep", "Bash(cedar:*)",
                "--disallowedTools", "WebFetch", "WebSearch", "Agent", "Task",
                "--disable-slash-commands", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--setting-sources", "", "--settings", '{"enabledPlugins":{},"hooks":{}}',
                "--no-session-persistence"]


class Team:
    def __init__(self, doc: Path, out: Path, work: Path, model: str, effort: str):
        self.doc, self.out, self.work, self.model, self.effort = doc, out, work, model, effort
        self.pending: dict[str, list[tuple[str, str]]] = defaultdict(list)
        self.turns: list[dict] = []
        self.audits = 0
        for d in (out / "transcripts", out / "notes"):
            d.mkdir(parents=True, exist_ok=True)
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)

    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        with open(self.out / "run.log", "a") as f:
            f.write(line + "\n")

    def folder(self, role: str) -> Path:
        name = f"auditor_{self.audits}" if role == "auditor" else role
        return self.work / name

    def stage_files(self, role: str, f: Path) -> None:
        """Give the role the files it may see, fresh from their owners."""
        f.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.doc, f / "document.md")
        author, verifier = self.work / "author", self.work / "verifier"
        if role in ("verifier", "arbiter", "auditor"):
            for name in ("schema.cedarschema",) + (("policies.cedar",) if role != "verifier" else ()):
                if (author / name).exists():
                    shutil.copy(author / name, f / name)
        if role == "arbiter" and (verifier / "target").exists():
            shutil.rmtree(f / "target", ignore_errors=True)
            shutil.copytree(verifier / "target", f / "target")

    def prompt(self, role: str) -> str:
        first = not any(t["role"] == role for t in self.turns)
        parts = [ARCHITECTURE, f"You are the {role}. Your folder is the current directory; document.md is the document."]
        if not first and role != "auditor":
            parts.append("This is not your first turn; your folder holds what you left in it.")
        for sender, text in self.pending.pop(role, []):
            parts.append(f"Note from the {sender}:\n\n{text.strip()}")
        return "\n\n".join(parts)

    def turn(self, role: str) -> None:
        f = self.folder(role)
        self.stage_files(role, f)
        prompt = self.prompt(role)
        n = len(self.turns) + 1
        (self.out / "transcripts" / f"{n:02d}_{role}.prompt.md").write_text(prompt)
        self.log(f"turn {n}: {role}")
        cmd = ["claude", "--print", prompt, "--model", self.model, "--effort", self.effort] + CLAUDE_FLAGS
        env = {**os.environ, "CVC5": CVC5_PATH}
        t0 = time.time()
        with open(self.out / "transcripts" / f"{n:02d}_{role}.jsonl", "w") as log:
            r = subprocess.run(cmd, cwd=f, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                               env=env, timeout=3600)
        result = {}
        for line in (self.out / "transcripts" / f"{n:02d}_{role}.jsonl").read_text(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "result":
                result = ev
        sent = self.collect_notes(role, f, n)
        self.turns.append({"n": n, "role": role, "exit": r.returncode, "seconds": round(time.time() - t0),
                           "cost_usd": result.get("total_cost_usd"), "num_turns": result.get("num_turns"),
                           "notes_to": sent})
        self.log(f"turn {n}: {role} done in {round(time.time() - t0)}s, exit {r.returncode}, notes to {sent or 'none'}")
        shutil.copytree(self.work, self.out / "folders", dirs_exist_ok=True)

    def collect_notes(self, role: str, f: Path, n: int) -> list[str]:
        sent = []
        for note in sorted((f / "notes").glob("to_*.md")) if (f / "notes").exists() else []:
            to = note.stem[3:]
            dest = self.out / "notes" / f"{n:02d}_{role}_to_{to}.md"
            shutil.copy(note, dest)
            if to in ROUTES.get(role, set()):
                self.pending[to].append((role, note.read_text()))
                sent.append(to)
            else:
                dest.rename(dest.with_suffix(".blocked.md"))
            note.unlink()
        return sent

    def run(self, rounds: int, audits: int) -> dict:
        t0 = time.time()
        self.turn("author")
        self.turn("verifier")
        settled = False
        for _ in range(rounds):
            self.turn("arbiter")
            back = [r for r in ("author", "verifier") if self.pending.get(r)]
            for r in back:
                self.turn(r)
            if back:
                continue
            if self.audits >= audits:
                settled = True
                break
            self.audits += 1
            self.turn("auditor")
            if not self.pending.get("arbiter"):
                settled = True
                break
        return self.finish(settled, round(time.time() - t0))

    def finish(self, settled: bool, seconds: int) -> dict:
        author, verifier, arbiter = self.work / "author", self.work / "verifier", self.work / "arbiter"
        final = self.out / "final"
        final.mkdir(exist_ok=True)
        for src, name in ((author, "schema.cedarschema"), (author, "policies.cedar"), (arbiter, "docket.md")):
            if (src / name).exists():
                shutil.copy(src / name, final / name)
        if (verifier / "target").exists():
            shutil.rmtree(final / "target", ignore_errors=True)
            shutil.copytree(verifier / "target", final / "target")
        for name in ("schema.cedarschema", "policies.cedar"):  # same file names as the baselines
            if (final / name).exists():
                shutil.copy(final / name, self.out / name)
        summary = {"settled": settled, "seconds": seconds, "turns": self.turns, "audits": self.audits,
                   "model": self.model, "effort": self.effort,
                   "cost_usd": round(sum(t["cost_usd"] or 0 for t in self.turns), 2),
                   "unsent_notes": {k: len(v) for k, v in self.pending.items() if v}}
        summary["check"] = self.final_check(final)
        (self.out / "summary.json").write_text(json.dumps(summary, indent=1))
        self.log(f"done: settled={settled}, {len(self.turns)} turns, {seconds}s, ${summary['cost_usd']}, "
                 f"check={ {k: v for k, v in summary['check'].items() if k != 'signatures'} }")
        return summary

    def final_check(self, final: Path) -> dict:
        """Per request type: must_allow implies the policy (floor), the policy implies may_allow (ceiling)."""
        s, p = final / "schema.cedarschema", final / "policies.cedar"
        if not (s.exists() and p.exists()):
            return {"error": "schema or policy missing"}
        schema, policy = s.read_text(), p.read_text()
        ok, out = cedar.validate(schema, policy)
        res = {"policy_valid": ok, "signatures": {}}
        targets = {k: final / "target" / f"{k}.cedar" for k in ("must_allow", "may_allow")}
        for k, t in targets.items():
            res[f"{k}_valid"] = cedar.validate(schema, t.read_text())[0] if t.exists() else None
        if not ok or not all(t.exists() for t in targets.values()):
            return res
        tally = defaultdict(int)
        for pt, a, rt in cedar.schema_triples(schema):
            row = {}
            for kind, k in (("floor", "must_allow"), ("ceiling", "may_allow")):
                holds, _ = cedar.check(schema, pt, a, rt, kind, policy, targets[k].read_text())
                row[kind] = holds
                tally[f"{kind}_{ {True: 'holds', False: 'fails', None: 'unknown'}[holds] }"] += 1
            res["signatures"][f"{pt} {a} {rt}"] = row
        res.update(tally)
        res["request_types"] = len(res["signatures"])
        return res


WORK_ROOT = Path("/private/tmp/claude-501/-Users-zeitgeist-Documents-Intent-verification-agent/"
                 "0a7136bc-0f68-4e30-94b3-f6c987ccb8ff/scratchpad/agentwork/team")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("doc")
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--rounds", type=int, default=6)
    ap.add_argument("--audits", type=int, default=3)
    a = ap.parse_args()
    doc, out = Path(a.doc).resolve(), Path(a.out).resolve()
    # Agents work outside any git repository, so no project memory or CLAUDE.md is loaded (as for the baselines).
    work = WORK_ROOT / f"{out.parent.name}_{out.name}"
    Team(doc, out, work, a.model, a.effort).run(a.rounds, a.audits)


if __name__ == "__main__":
    main()
