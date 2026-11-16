"""The source DAG (sentences, units, parts and the links between them), intent-map coverage, and test obligations."""
from __future__ import annotations

import re

PARTS = {"title", "description", "basic_flow", "alternative_flow", "precondition", "postcondition", "glossary",
         "system_wide", "nonfunctional", "other"}
STEPS = {"description", "basic_flow", "alternative_flow", "postcondition"}


def sid_index(sid: str) -> int:
    return int(sid[1:])


def expand(key: str, ids: list[str]) -> list[str]:
    """'s3' or 's3-s9' -> the sentence ids it names."""
    m = re.fullmatch(r"(s\d+)\s*-\s*(s\d+)", key.strip())
    if not m:
        return [key.strip()] if key.strip() in ids else []
    a, b = sid_index(m.group(1)), sid_index(m.group(2))
    return [s for s in ids if a <= sid_index(s) <= b]


def structure_problems(structure: dict, sentences: list[dict]) -> list[str]:
    ids = [s["id"] for s in sentences]
    units = {u.get("id") for u in structure.get("units", [])}
    seen: dict[str, int] = {}
    problems = []
    for sp in structure.get("spans", []):
        if sp.get("part") not in PARTS:
            problems.append(f"span {sp.get('from')}-{sp.get('to')}: part {sp.get('part')!r} is not one of {sorted(PARTS)}")
        if sp.get("unit") not in units:
            problems.append(f"span {sp.get('from')}-{sp.get('to')}: unit {sp.get('unit')!r} is not in units")
        for s in expand(f"{sp.get('from')}-{sp.get('to')}", ids):
            seen[s] = seen.get(s, 0) + 1
    missing = [s for s in ids if s not in seen]
    double = [s for s, n in seen.items() if n > 1]
    if missing:
        problems.append(f"{len(missing)} sentences are in no span: {compress(missing)}")
    if double:
        problems.append(f"{len(double)} sentences are in more than one span: {compress(double)}")
    return problems


def compress(ids: list[str]) -> str:
    """s1,s2,s3,s7 -> 's1-s3, s7'."""
    out, run = [], []
    for s in sorted(ids, key=sid_index):
        if run and sid_index(s) == sid_index(run[-1]) + 1:
            run.append(s)
        else:
            if run:
                out.append(run[0] if len(run) == 1 else f"{run[0]}-{run[-1]}")
            run = [s]
    if run:
        out.append(run[0] if len(run) == 1 else f"{run[0]}-{run[-1]}")
    return ", ".join(out)


def build_dag(structure: dict, sentences: list[dict]) -> dict:
    ids = [s["id"] for s in sentences]
    text = {s["id"]: s["text"] for s in sentences}
    label = {}
    for sp in structure["spans"]:
        for s in expand(f"{sp['from']}-{sp['to']}", ids):
            label[s] = (sp["unit"], sp["part"])
    nodes = [{"id": s, "text": text[s], "unit": label[s][0], "part": label[s][1]} for s in ids]
    edges = []
    by_unit: dict[str, list[dict]] = {}
    for n in nodes:
        by_unit.setdefault(n["unit"], []).append(n)
    for u, ns in by_unit.items():
        pre = [n["id"] for n in ns if n["part"] == "precondition"]
        alts = [n["id"] for n in ns if n["part"] == "alternative_flow"]
        for p in pre:
            edges += [{"from": p, "to": n["id"], "type": "precondition_of"} for n in ns if n["part"] in STEPS]
        edges += [{"from": a, "to": u, "type": "alternative_of"} for a in alts]
    edges += [{"from": n["id"], "to": "system", "type": "system_wide"} for n in nodes if n["part"] == "system_wide"]
    return {"units": structure["units"], "nodes": nodes, "edges": edges}


def norm(name: str) -> str:
    """'Ns::Student' -> 'Student'; 'Ns::Action::"read"' or 'Action::"read"' -> 'read'."""
    m = re.search(r'Action::"([^"]+)"', name)
    if m:
        return m.group(1)
    return name.split("::")[-1].strip('"')


def coverage_problems(intent: dict, dag: dict, triples: list[tuple[str, str, str]]) -> list[str]:
    ids = [n["id"] for n in dag["nodes"]]
    need = {n["id"] for n in dag["nodes"] if n["part"] != "title"}
    cited = set()
    for r in intent.get("request_types", []):
        for s in r.get("sources", []):
            cited |= set(expand(s, ids))
    for key in (intent.get("accounted") or {}):
        cited |= set(expand(key, ids))
    problems = []
    gap = sorted(need - cited, key=sid_index)
    if gap:
        problems.append(f"{len(gap)} sentences are neither a source of a request type nor accounted for: "
                        f"{compress(gap)}")
    named = {(norm(r.get("principal", "")), norm(r.get("action", "")), norm(r.get("resource", "")))
             for r in intent.get("request_types", [])}
    for p, a, r in triples:
        if (norm(p), norm(a), norm(r)) not in named:
            problems.append(f"schema request type ({norm(p)}, {norm(a)}, {norm(r)}) is not in the intent map")
    for t in named:
        if t not in {(norm(p), norm(a), norm(r)) for p, a, r in triples}:
            problems.append(f"intent-map request type {t} is not a request type of the schema")
    return problems


def obligations(intent: dict, dag: dict) -> list[dict]:
    """What the test suite must contain. Each obligation: id, kind, request type (or none), sentence (or none),
    unit. Kinds: allow and deny per request type; source per governing sentence; precondition per precondition of
    the request type's units; alternative per alternative flow of a unit; system_wide per system-wide rule."""
    ids = [n["id"] for n in dag["nodes"]]
    node = {n["id"]: n for n in dag["nodes"]}
    out = []
    rts = intent.get("request_types", [])
    units_of: dict[str, set[str]] = {}
    for r in rts:
        srcs = [s for k in r.get("sources", []) for s in expand(k, ids)]
        units_of[r["id"]] = {node[s]["unit"] for s in srcs}
        sig = (norm(r["principal"]), norm(r["action"]), norm(r["resource"]))
        unit = sorted(units_of[r["id"]])[0] if units_of[r["id"]] else None
        out.append({"id": f"{r['id']}.allow", "kind": "allow", "rt": r["id"], "sig": sig, "unit": unit})
        out.append({"id": f"{r['id']}.deny", "kind": "deny", "rt": r["id"], "sig": sig, "unit": unit})
        for s in srcs:
            if node[s]["part"] not in ("title", "glossary"):
                out.append({"id": f"{r['id']}.{s}", "kind": "source", "rt": r["id"], "sig": sig, "sentence": s,
                            "unit": node[s]["unit"]})
        for u in units_of[r["id"]]:
            for n in dag["nodes"]:
                if n["unit"] == u and n["part"] == "precondition" and n["id"] not in srcs:
                    out.append({"id": f"{r['id']}.{n['id']}", "kind": "precondition", "rt": r["id"], "sig": sig,
                                "sentence": n["id"], "unit": u})
    for n in dag["nodes"]:
        if n["part"] == "alternative_flow":
            rel = [r["id"] for r in rts if n["unit"] in units_of[r["id"]]]
            if rel:
                out.append({"id": f"alt.{n['id']}", "kind": "alternative", "rts": rel, "sentence": n["id"],
                            "unit": n["unit"]})
        if n["part"] == "system_wide":
            out.append({"id": f"sys.{n['id']}", "kind": "system_wide", "sentence": n["id"], "unit": "system"})
    return out


def dismissals(intent: dict, dag: dict) -> list[dict]:
    """One obligation per sentence the designer set aside (accounted with a reason and cited by no request type):
    a test writer must agree with the reason or report a gap."""
    ids = [n["id"] for n in dag["nodes"]]
    node = {n["id"]: n for n in dag["nodes"]}
    cited = {s for r in intent.get("request_types", []) for k in r.get("sources", []) for s in expand(k, ids)}
    out = []
    for key, reason in (intent.get("accounted") or {}).items():
        for s in expand(key, ids):
            if s not in cited and node[s]["part"] != "title":
                out.append({"id": f"dismiss.{s}", "kind": "dismissed", "sentence": s, "unit": node[s]["unit"],
                            "reason": reason})
    return out


def test_sig(t: dict) -> tuple[str, str, str]:
    req = t.get("request", {})
    def typ(x: str) -> str:
        return norm(x.rsplit("::", 1)[0]) if "::" in x else x
    return typ(req.get("principal", "")), norm(req.get("action", "")), typ(req.get("resource", ""))


def unmet(obls: list[dict], tests: list[dict], untestable: dict) -> list[dict]:
    """Obligations with no test and no recorded reason."""
    rt_sig = {}
    for o in obls:
        if "sig" in o:
            rt_sig[o["rt"]] = o["sig"]
    out = []
    for o in obls:
        if o["id"] in untestable:
            continue
        ok = False
        for t in tests:
            sig, srcs, dec = test_sig(t), set(t.get("sources") or []), t.get("decision")
            if o["kind"] == "allow":
                ok = sig == o["sig"] and dec == "allow"
            elif o["kind"] == "deny":
                ok = sig == o["sig"] and dec == "deny"
            elif o["kind"] in ("source", "precondition"):
                ok = sig == o["sig"] and o["sentence"] in srcs
            elif o["kind"] == "alternative":
                ok = o["sentence"] in srcs and sig in {rt_sig.get(r) for r in o["rts"]}
            else:
                ok = o["sentence"] in srcs
            if ok:
                break
        if not ok:
            out.append(o)
    return out
