"""check.py — run it as often as you like: python3 check.py [--witnesses]

Shows what the rest of the team will see: cedar validation, intent-map coverage against dag.json, the result of every
test in tests.json against your policy, and (with --witnesses) one request per permit that the policy allows, as the
Cedar solver finds it. Uses only the Cedar CLI and the files in this folder."""
import json
import os
import re
import subprocess
import sys
import tempfile

CEDAR = os.environ.get("CEDAR", "cedar")
CVC5 = os.environ.get("CVC5", "")


def run(args, timeout=300):
    return subprocess.run([CEDAR] + args, capture_output=True, text=True, timeout=timeout)


def triples(schema):
    r = run(["translate-schema", "--direction", "cedar-to-json", "--schema", schema])
    out = set()
    for ns, body in json.loads(r.stdout).items():
        pre = f"{ns}::" if ns else ""
        q = lambda n: n if "::" in n else pre + n
        for a, spec in (body.get("actions") or {}).items():
            at = spec.get("appliesTo") or {}
            for p in at.get("principalTypes") or []:
                for res in at.get("resourceTypes") or []:
                    out.add((q(p), a, q(res)))
    return sorted(out)


def norm(name):
    m = re.search(r'Action::"([^"]+)"', name)
    return m.group(1) if m else name.split("::")[-1].strip('"')


def expand(key, ids):
    m = re.fullmatch(r"(s\d+)\s*-\s*(s\d+)", key.strip())
    if not m:
        return [key.strip()] if key.strip() in ids else []
    a, b = int(m.group(1)[1:]), int(m.group(2)[1:])
    return [s for s in ids if a <= int(s[1:]) <= b]


def coverage(dag, intent, trip):
    ids = [n["id"] for n in dag["nodes"]]
    need = {n["id"] for n in dag["nodes"] if n["part"] != "title"}
    cited = set()
    for r in intent.get("request_types", []):
        for s in r.get("sources", []):
            cited |= set(expand(s, ids))
    for k in intent.get("accounted") or {}:
        cited |= set(expand(k, ids))
    out = []
    gap = sorted(need - cited, key=lambda s: int(s[1:]))
    if gap:
        out.append(f"{len(gap)} sentences neither cited nor accounted for: {', '.join(gap[:60])}")
    named = {(norm(r.get("principal", "")), norm(r.get("action", "")), norm(r.get("resource", "")))
             for r in intent.get("request_types", [])}
    have = {(norm(p), a, norm(r)) for p, a, r in trip}
    out += [f"schema request type {t} is not in the intent map" for t in sorted(have - named)]
    out += [f"intent-map request type {t} is not in the schema" for t in sorted(named - have)]
    return out


def run_tests(tests):
    with tempfile.TemporaryDirectory() as d:
        t = os.path.join(d, "t.json")
        json.dump([{**x, "reason": x.get("reason") or [], "num_errors": x.get("num_errors", 0)} for x in tests],
                  open(t, "w"))
        r = run(["run-tests", "--schema", "schema.cedarschema", "--policies", "policies.cedar", "--tests", t,
                 "-f", "plain"], timeout=900)
    res = {}
    for line in (r.stdout + r.stderr).splitlines():
        m = re.match(r"^  test (.+?) \.\.\. (ok|fail: (.*)|error:)", line)
        if m:
            res[m.group(1)] = "ok" if m.group(2) == "ok" else (m.group(3) or "error")
    return res


def policies(text):
    out, cur, depth, i, n = [], [], 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            cur.append(text[i:j + 1]); i = j + 1; continue
        if text.startswith("//", i):
            j = text.find("\n", i); i = n if j < 0 else j; continue
        depth += {"(": 1, "{": 1, "[": 1, ")": -1, "}": -1, "]": -1}.get(c, 0)
        cur.append(c)
        if c == ";" and depth == 0:
            out.append("".join(cur).strip()); cur = []
        i += 1
    return [p for p in out if p]


def witnesses(trip):
    out = []
    for k, pol in enumerate(policies(open("policies.cedar").read()), 1):
        m = re.search(r"\b(permit|forbid)\s*\(", pol)
        if not m or m.group(1) != "permit":
            continue
        scope = pol[m.start():pol.find(")", m.start()) + 1]
        acts = re.findall(r'Action::"([^"]+)"', scope)
        for p, a, r in trip:
            if acts and a not in acts:
                continue
            pm = re.search(r"principal\s+is\s+([\w:]+)", scope)
            rm = re.search(r"resource\s+is\s+([\w:]+)", scope)
            if (pm and norm(pm.group(1)) != norm(p)) or (rm and norm(rm.group(1)) != norm(r)):
                continue
            with tempfile.TemporaryDirectory() as d:
                f = os.path.join(d, "p.cedar"); open(f, "w").write(pol + "\n")
                ns = p.rsplit("::", 1)[0] + "::" if "::" in p else ""
                args = ["symcc"] + (["--cvc5-path", CVC5] if CVC5 else []) + [
                    "--counterexample", "--principal-type", p, "--action", f'{ns}Action::"{a}"',
                    "--resource-type", r, "--schema", "schema.cedarschema", "always-denies", "--policies", f]
                o = run(args, timeout=120)
            text = o.stdout + o.stderr
            if "does not hold" in text.lower() and "Counterexample found:" in text:
                w = text.split("Counterexample found:", 1)[1]
                w = "\n".join(l for l in w.strip().splitlines() if not re.fullmatch(r'\s*[\w:]*Action::"[^"]+",?\s*', l))
                out.append((k, (norm(p), a, norm(r)), w))
    return out


def main():
    ok = run(["validate", "--schema", "schema.cedarschema", "--policies", "policies.cedar"])
    print("== cedar validate:", "passes" if ok.returncode == 0 else "FAILS\n" + (ok.stdout + ok.stderr)[-3000:])
    if ok.returncode:
        return
    trip = triples("schema.cedarschema")
    if os.path.exists("dag.json") and os.path.exists("intent_map.json"):
        problems = coverage(json.load(open("dag.json")), json.load(open("intent_map.json")), trip)
        print("== coverage:", "complete" if not problems else "\n- " + "\n- ".join(problems))
    if os.path.exists("tests.json"):
        tests = json.load(open("tests.json"))
        res = run_tests(tests)
        bad = [t for t in tests if res.get(t.get("name")) != "ok"]
        print(f"== tests: {len(tests) - len(bad)}/{len(tests)} pass")
        for t in bad[:80]:
            print(f"- {t.get('name')}: expected {t.get('decision')}, got {res.get(t.get('name'), 'not run')}; "
                  f"sources {t.get('sources')}")
    open_p = []
    for k, pol in enumerate(policies(open("policies.cedar").read()), 1):
        m = re.search(r"\b(permit)\s*\(\s*principal\s*,", pol)
        if m and not re.search(r"\bprincipal\s+is\b|principal\s*==|principal\s+in\b|principal\s+is\s", pol):
            open_p.append(f"permit #{k}: " + " ".join(pol[m.start():].split())[:160])
    if open_p:
        print("== permits whose scope leaves the principal open (any principal type the schema lets reach the "
              "action matches; nothing in the policy itself names who may act):")
        for x in open_p[:60]:
            print("- " + x)
    if "--witnesses" in sys.argv:
        for k, sig, w in witnesses(trip):
            print(f"== permit #{k} allows, for {sig}:\n{w}\n")


if __name__ == "__main__":
    main()
