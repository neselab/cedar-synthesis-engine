"""Run a test suite with `cedar run-tests` and read back one result per test."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from autocedar.grounding import CEDAR_PATH

LINE = re.compile(r"^  test (.+?) \.\.\. (ok|fail: (.*)|error:)\s*$")


def runnable(t: dict) -> dict:
    """The test as cedar run-tests reads it: extra fields are kept; reason and num_errors get neutral defaults."""
    return {**t, "reason": t.get("reason") or [], "num_errors": t.get("num_errors", 0)}


def run_tests(schema: Path, policy_text: str, tests: list[dict]) -> dict[str, dict]:
    """name -> {"status": "ok" | "fail" | "error", "detail": ...}. Names must be unique."""
    if not tests:
        return {}
    with tempfile.TemporaryDirectory() as d:
        p, t = Path(d) / "p.cedar", Path(d) / "t.json"
        p.write_text(policy_text)
        t.write_text(json.dumps([runnable(x) for x in tests]))
        r = subprocess.run([CEDAR_PATH, "run-tests", "--schema", str(schema), "--policies", str(p), "--tests", str(t),
                            "-f", "plain"], capture_output=True, text=True, timeout=600)
    out, res, cur = r.stdout + r.stderr, {}, None
    for line in out.splitlines():
        m = LINE.match(line)
        if m:
            name, verdict = m.group(1), m.group(2)
            cur = name
            if verdict == "ok":
                res[name] = {"status": "ok", "detail": ""}
            elif verdict.startswith("fail"):
                res[name] = {"status": "fail", "detail": m.group(3)}
            else:
                res[name] = {"status": "error", "detail": ""}
        elif cur and res.get(cur, {}).get("status") == "error" and line.strip() and not line.startswith("results:"):
            res[cur]["detail"] = (res[cur]["detail"] + " " + line.strip())[:600]
    if not res and tests:   # the whole file was rejected (for example, it is not valid JSON for run-tests)
        return {x.get("name", "?"): {"status": "error", "detail": out[-600:]} for x in tests}
    return res


def well_formed(schema: Path, tests: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """Split tests into those cedar can run (against the empty policy) and those it rejects (name -> error)."""
    names = [t.get("name") for t in tests]
    dup = {n for n in names if names.count(n) > 1}
    res = run_tests(schema, "", [t for t in tests if t.get("name") and t.get("name") not in dup])
    good, bad = [], {}
    for t in tests:
        n = t.get("name")
        if not n:
            bad[str(t)[:60]] = "test has no name"
        elif n in dup:
            bad[n] = "name is used by more than one test"
        elif " ... " in n:
            bad[n] = "name must not contain ' ... '"
        elif res.get(n, {}).get("status") in ("ok", "fail"):
            good.append(t)
        else:
            bad[n] = res.get(n, {}).get("detail") or "cedar did not run this test"
    return good, bad
