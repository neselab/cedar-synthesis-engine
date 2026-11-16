"""Over-permission probe: for every permit and every request type it can match, ask SymCC for one request that the
permit allows (a witness). A judge who never sees the policy decides from the document whether each witness should be
allowed; the ones it should not become deny tests."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile

from autocedar.charter import cedar
from autocedar.grounding import CEDAR_PATH, CVC5_PATH, _action_literal


def split_policies(text: str) -> list[str]:
    """Top-level Cedar policies (annotations included), split at ';' outside strings, comments and brackets."""
    out, cur, depth, i, n = [], [], 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            cur.append(text[i:j + 1]); i = j + 1; continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            i = j; continue
        if c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
        cur.append(c)
        if c == ";" and depth == 0:
            out.append("".join(cur).strip()); cur = []
        i += 1
    return [p for p in out if p]


def head(policy: str) -> str:
    """The scope part of a policy: from 'permit' or 'forbid' to the matching ')'."""
    m = re.search(r"\b(permit|forbid)\s*\(", policy)
    if not m:
        return ""
    depth, j = 0, m.end() - 1
    for k in range(j, len(policy)):
        depth += {"(": 1, ")": -1}.get(policy[k], 0)
        if depth == 0:
            return policy[m.start():k + 1]
    return policy[m.start():]


def matches(scope: str, triple: tuple[str, str, str]) -> bool:
    p, a, r = triple
    short = lambda t: t.split("::")[-1]
    acts = re.findall(r'Action::"([^"]+)"', scope)
    if re.search(r"\baction\s*(==|in)", scope) and acts and a not in acts:
        return False
    pm = re.search(r"\bprincipal\s+is\s+([\w:]+)", scope)
    if pm and short(pm.group(1)) != short(p):
        return False
    rm = re.search(r"\bresource\s+is\s+([\w:]+)", scope)
    if rm and short(rm.group(1)) != short(r):
        return False
    return True


def witness(schema_text: str, policy: str, triple: tuple[str, str, str]) -> str | None:
    """The counterexample SymCC prints for 'this permit always denies', or None if it does deny everything."""
    p, a, r = triple
    with tempfile.TemporaryDirectory() as d:
        s, pf = os.path.join(d, "s.cedarschema"), os.path.join(d, "p.cedar")
        open(s, "w").write(schema_text)
        open(pf, "w").write(policy + "\n")
        try:
            res = subprocess.run([CEDAR_PATH, "symcc", "--cvc5-path", CVC5_PATH, "--counterexample",
                                  "--principal-type", p, "--action", _action_literal(a, p), "--resource-type", r,
                                  "--schema", s, "always-denies", "--policies", pf],
                                 capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return None
    out = res.stdout + res.stderr
    if "does not hold" not in out.lower():
        return None
    k = out.find("Counterexample found:")
    if k < 0:
        return None
    lines = [l for l in out[k + len("Counterexample found:"):].strip().splitlines()
             if not re.fullmatch(r'\s*[\w:]*Action::"[^"]+",?\s*', l)]   # the action entities add nothing
    return "\n".join(lines)[:4000]


def witnesses(schema_text: str, policy_text: str) -> list[dict]:
    triples = cedar.schema_triples(schema_text)
    out = []
    for i, pol in enumerate(split_policies(policy_text), 1):
        scope = head(pol)
        if not scope.startswith("permit"):
            continue
        m = re.search(r'@id\("([^"]+)"\)', pol)
        pid = m.group(1) if m else f"policy{i}"
        for t in triples:
            if matches(scope, t):
                w = witness(schema_text, pol, t)
                if w:
                    out.append({"id": f"w{len(out) + 1}", "permit": pid, "request_type": list(t), "witness": w})
    return out


def _attrs(schema: dict, qualified: str) -> dict:
    ns, _, short = qualified.rpartition("::")
    body = schema.get(ns, {})
    shape = (body.get("entityTypes", {}).get(short) or {}).get("shape") or {}
    return shape.get("attributes") or {}


def _context(schema: dict, principal: str, action: str) -> dict:
    ns = principal.rpartition("::")[0]
    body = schema.get(ns, {})
    ctx = ((body.get("actions", {}).get(action) or {}).get("appliesTo") or {}).get("context") or {}
    if ctx.get("type") not in (None, "Record") and ctx.get("type") in (body.get("commonTypes") or {}):
        ctx = body["commonTypes"][ctx["type"]]
    elif ctx.get("type") == "EntityOrCommon" and ctx.get("name") in (body.get("commonTypes") or {}):
        ctx = body["commonTypes"][ctx["name"]]
    return ctx.get("attributes") or {}


def corners(schema: dict, triple: tuple[str, str, str], policy: str = "") -> list[tuple[str, str]]:
    """Conditions that put a request where over-permission hides: an attribute of the resource that refers to some
    other principal, or a Boolean context flag that is false."""
    p, a, r = triple
    short = p.rpartition("::")[2]
    out = []
    for name, t in _attrs(schema, r).items():
        typ = t.get("type")
        target = t.get("name", "").rpartition("::")[2]
        if typ in ("Entity", "EntityOrCommon") and target == short:
            guard = f"resource has {name} && " if t.get("required") is False else ""
            out.append((f"resource.{name} is not the principal", f"{guard}resource.{name} != principal"))
        elif typ == "Set" and (t.get("element") or {}).get("name", "").rpartition("::")[2] == short:
            guard = f"resource has {name} && " if t.get("required") is False else ""
            out.append((f"the principal is not in resource.{name}", f"{guard}!resource.{name}.contains(principal)"))
    used = lambda who, name: re.search(rf"\b{who}\s+has\s+{name}\b|\b{who}\.{name}\b", policy) is not None
    for name, t in _attrs(schema, r).items():   # an optional attribute the rule tests must not open access if missing
        if t.get("required") is False and used("resource", name):
            out.append((f"resource.{name} is missing", f"!(resource has {name})"))
    for name, t in _context(schema, p, a).items():
        if t.get("required") is False and used("context", name):
            out.append((f"context.{name} is missing", f"!(context has {name})"))
    for name, t in _attrs(schema, p).items():
        guard = f"principal has {name} && " if t.get("required") is False else ""
        if t.get("type") == "Set":
            out.append((f"principal.{name} is empty", f"{guard}principal.{name}.isEmpty()"))
        elif t.get("type") == "Boolean" or (t.get("type") == "EntityOrCommon" and t.get("name") == "Bool"):
            out.append((f"principal.{name} is false", f"{guard}principal.{name} == false"))
    for name, t in _context(schema, p, a).items():
        if t.get("type") == "Boolean" or (t.get("type") == "EntityOrCommon" and t.get("name") == "Bool"):
            guard = f"context has {name} && " if t.get("required") is False else ""
            out.append((f"context.{name} is false", f"{guard}context.{name} == false"))
    return out[:14]


def corner_witnesses(schema_text: str, policy_text: str) -> list[dict]:
    schema = cedar.schema_json(schema_text)
    triples = cedar.schema_triples(schema_text)
    out = []
    for i, pol in enumerate(split_policies(policy_text), 1):
        scope = head(pol)
        if not scope.startswith("permit"):
            continue
        m = re.search(r'@id\("([^"]+)"\)', pol)
        pid = m.group(1) if m else f"policy{i}"
        for t in triples:
            if not matches(scope, t):
                continue
            for label, cond in corners(schema, t, pol):
                w = witness(schema_text, pol.rstrip().rstrip(";") + f"\nwhen {{ {cond} }};", t)
                if w:
                    out.append({"id": f"c{len(out) + 1}", "permit": pid, "request_type": list(t), "corner": label,
                                "witness": w})
    return out
