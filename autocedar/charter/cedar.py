"""Cedar CLI and SymCC helpers for the Charter pipeline."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile

from autocedar.grounding import CEDAR_PATH, CVC5_PATH, _action_literal


def _run(args: list[str], stdin: str | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    env = {**os.environ, "CVC5": CVC5_PATH} if CVC5_PATH else None
    return subprocess.run([CEDAR_PATH] + args, input=stdin, capture_output=True, text=True, timeout=timeout, env=env)


def _tmp(text: str, suffix: str) -> str:
    f = tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False)
    f.write(text)
    f.close()
    return f.name


def schema_json(schema_text: str) -> dict:
    r = _run(["translate-schema", "--direction", "cedar-to-json"], stdin=schema_text)
    if r.returncode:
        raise ValueError(r.stdout + r.stderr)
    return json.loads(r.stdout)


def schema_triples(schema_text: str) -> list[tuple[str, str, str]]:
    """(principal type, action, resource type), namespace-qualified."""
    out = []
    for ns, body in schema_json(schema_text).items():
        pre = f"{ns}::" if ns else ""
        q = lambda n: n if "::" in n else pre + n
        for action, spec in (body.get("actions") or {}).items():
            at = spec.get("appliesTo") or {}
            for p in at.get("principalTypes") or []:
                for r in at.get("resourceTypes") or []:
                    out.append((q(p), action, q(r)))
    return sorted(set(out))


def validate_schema(schema_text: str) -> tuple[bool, str]:
    path = _tmp(schema_text, ".cedarschema")
    try:
        r = _run(["check-parse", "--schema", path])
        return r.returncode == 0, (r.stdout + r.stderr)[-3000:]
    finally:
        os.remove(path)


def validate(schema_text: str, policy_text: str) -> tuple[bool, str]:
    s, p = _tmp(schema_text, ".cedarschema"), _tmp(policy_text, ".cedar")
    try:
        r = _run(["validate", "--schema", s, "--policies", p])
        return r.returncode == 0, (r.stdout + r.stderr)[-4000:]
    finally:
        os.remove(s), os.remove(p)


def policies(policy_text: str) -> dict:
    p = _tmp(policy_text, ".cedar")
    try:
        r = _run(["translate-policy", "--direction", "cedar-to-json", "--policies", p])
        return json.loads(r.stdout).get("staticPolicies", {}) if r.returncode == 0 else {}
    finally:
        os.remove(p)


def check(schema_text: str, principal_type: str, action: str, resource_type: str, kind: str,
          policy_text: str, term_text: str, timeout: int = 90) -> tuple[bool | None, str]:
    """kind floor: term -> policy; ceiling: policy -> term; invariant: policy and term disjoint.
    Returns (holds, solver output); holds is None when the check could not run."""
    s = _tmp(schema_text, ".cedarschema")
    a, b = _tmp(policy_text, ".cedar"), _tmp(term_text, ".cedar")
    try:
        common = ["symcc", "--principal-type", principal_type, "--action", _action_literal(action, principal_type),
                  "--resource-type", resource_type, "--schema", s]
        if kind == "floor":
            args = common + ["implies", "--policies1", b, "--policies2", a]
        elif kind == "ceiling":
            args = common + ["implies", "--policies1", a, "--policies2", b]
        else:
            args = common + ["disjoint", "--policies1", a, "--policies2", b]
        try:
            r = _run(args, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, "solver timed out"
        out = r.stdout + r.stderr
        low = out.lower()
        if "verified" in low:
            return True, out
        if "does not hold" in low:
            return False, out[:3000]
        return None, out[-1500:]
    finally:
        for f in (s, a, b):
            os.remove(f)
